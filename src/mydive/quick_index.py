"""Cross-platform instant App & File Quick Indexer (v0.4.2).

Provides Spotlight / Everything-grade local retrieval for both the Siri capsule
quick-search button and AI agent / MCP file lookup tools:

- macOS: scans `/Applications`, `/System/Applications`, `~/Applications` for
  apps (with Chinese alias matching) and uses native `mdfind` (Spotlight kernel
  index, zero background CPU) + lightweight SQLite FTS5 hot-directory fallback.
- Windows: scans Start Menu `.lnk` shortcuts for apps and uses a 3-tier file
  retrieval stack: Everything CLI (`es.exe`) when installed -> SQLite FTS5
  hot-directory index (Desktop/Documents/Downloads/workspaces, zero UAC).
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any


_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "wechat": ("微信", "wx", "weixin"),
    "feishu": ("飞书", "lark", "fs"),
    "lark": ("飞书", "feishu"),
    "dingtalk": ("钉钉", "dd", "dingding"),
    "visual studio code": ("vscode", "code", "vs code", "编辑器"),
    "cursor": ("cursor", "编辑器"),
    "google chrome": ("chrome", "谷歌浏览器", "浏览器"),
    "firefox": ("火狐", "火狐浏览器", "浏览器"),
    "safari": ("safari", "浏览器"),
    "microsoft edge": ("edge", "浏览器"),
    "finder": ("访达", "文件管理器"),
    "terminal": ("终端", "命令行", "shell"),
    "iterm": ("终端", "iterm2"),
    "notes": ("备忘录", "笔记"),
    "system settings": ("系统设置", "设置", "偏好设置"),
    "system preferences": ("系统设置", "设置"),
    "adobe photoshop": ("photoshop", "ps", "修图"),
    "photoshop": ("ps", "修图"),
    "spotify": ("音乐", "spotify"),
    "qq": ("qq", "企鹅"),
    "wps": ("wps", "文档", "表格"),
    "obsidian": ("obsidian", "笔记"),
    "notion": ("notion", "笔记"),
    "xcode": ("xcode", "开发"),
    "activity monitor": ("活动监视器", "任务管理器"),
    "calculator": ("计算器", "calc"),
    "preview": ("预览", "看图"),
    "notepad": ("记事本",),
    "windows terminal": ("终端", "wt", "命令行"),
}

_SKIP_DIRS = {
    ".git",
    ".svn",
    ".hg",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".cache",
    "Library",
    "AppData",
}


def _compact_path(path_str: str) -> str:
    try:
        home = str(Path.home())
        if path_str.startswith(home):
            return "~" + path_str[len(home) :]
    except Exception:
        pass
    return path_str


def _fuzzy_score(query: str, name: str, aliases: tuple[str, ...] = ()) -> float:
    q = query.strip().lower()
    if not q:
        return 0.5
    nl = name.lower()
    if nl == q:
        return 100.0
    if nl.startswith(q):
        return 90.0 - min(15.0, (len(nl) - len(q)) * 0.3)
    for al in aliases:
        al_l = al.lower()
        if al_l == q:
            return 95.0
        if al_l.startswith(q) or q in al_l:
            return 82.0
    idx = nl.find(q)
    if idx >= 0:
        boundary_bonus = 6.0 if idx == 0 or nl[idx - 1] in (" ", "-", "_", ".", "/") else 0.0
        return 72.0 + boundary_bonus - min(12.0, idx * 0.5)
    # Ordered subsequence fuzzy match (e.g. "vsc" -> "Visual Studio Code")
    qi = 0
    for ch in nl:
        if ch == q[qi]:
            qi += 1
            if qi == len(q):
                return 48.0 - min(10.0, (len(nl) - len(q)) * 0.15)
    return 0.0


def _aliases_for(name: str) -> tuple[str, ...]:
    low = name.lower()
    out: list[str] = []
    for k, vals in _APP_ALIASES.items():
        if k in low or low in k:
            out.extend(vals)
    return tuple(out)


def _find_everything_es() -> str | None:
    if sys.platform != "win32":
        return None
    found = shutil.which("es.exe") or shutil.which("es")
    if found:
        return found
    for cand in (
        Path("C:/Program Files/Everything/es.exe"),
        Path("C:/Program Files (x86)/Everything/es.exe"),
        Path.home() / "scoop" / "shims" / "es.exe",
    ):
        if cand.is_file():
            return str(cand)
    return None


class QuickIndexer:
    """Thread-safe cross-platform App & File Quick Search engine."""

    def __init__(self, root: Path | None = None, *, extra_dirs: list[Path] | None = None) -> None:
        self.base_dir = Path(root) if root is not None else (Path.home() / ".mydive")
        self.db_path = self.base_dir / "cache" / "quick_index.sqlite"
        self.extra_dirs = list(extra_dirs or [])
        self._lock = threading.RLock()
        self._apps_cache: list[dict[str, Any]] = []
        self._apps_loaded_at: float = 0.0
        self._last_indexed_at: float = 0.0
        self._indexed_files_count: int = 0
        self._indexing = False
        self._es_path = _find_everything_es()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=4.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS files (
                        path TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        name_lower TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'file',
                        ext TEXT NOT NULL DEFAULT '',
                        mtime REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_files_name_lower ON files(name_lower)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(mtime DESC)")
                cnt = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                self._indexed_files_count = int(cnt)
                conn.commit()
            finally:
                conn.close()

    def _hot_dirs(self) -> list[Path]:
        if self.extra_dirs:
            return [p for p in self.extra_dirs if p.exists()]
        home = Path.home()
        dirs = [home / "Desktop", home / "Documents", home / "Downloads"]
        return [d for d in dirs if d.is_dir()]

    def _scan_apps(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            if not force and self._apps_cache and (now - self._apps_loaded_at) < 120.0:
                return list(self._apps_cache)

        found: dict[str, dict[str, Any]] = {}
        if sys.platform == "darwin":
            roots = [
                Path("/Applications"),
                Path("/System/Applications"),
                Path("/System/Applications/Utilities"),
                Path.home() / "Applications",
            ]
            for root in roots:
                if not root.is_dir():
                    continue
                try:
                    entries = list(root.iterdir())
                except OSError:
                    continue
                for entry in entries:
                    if entry.suffix == ".app":
                        name = entry.stem
                        key = str(entry)
                        found[key] = {
                            "kind": "app",
                            "name": name,
                            "path": key,
                            "subtitle": _compact_path(key),
                            "ext": ".app",
                            "aliases": _aliases_for(name),
                            "source": "apps",
                        }
                    elif entry.is_dir() and not entry.name.startswith("."):
                        # 1 level deeper (e.g. /Applications/Adobe Photoshop 2025/*.app)
                        try:
                            for sub in entry.iterdir():
                                if sub.suffix == ".app":
                                    name = sub.stem
                                    key = str(sub)
                                    found[key] = {
                                        "kind": "app",
                                        "name": name,
                                        "path": key,
                                        "subtitle": _compact_path(key),
                                        "ext": ".app",
                                        "aliases": _aliases_for(name),
                                        "source": "apps",
                                    }
                        except OSError:
                            pass
        elif sys.platform == "win32":
            start_roots = []
            for env_name in ("ProgramData", "APPDATA"):
                val = os.environ.get(env_name)
                if val:
                    start_roots.append((Path(val) / "Microsoft" / "Windows" / "Start Menu" / "Programs", True))
            # Desktop shortcuts are top-level only — never recursively walk nested Desktop project dirs.
            start_roots.append((Path.home() / "Desktop", False))
            for root, recursive in start_roots:
                if not root.is_dir():
                    continue
                try:
                    it = root.rglob("*.lnk") if recursive else root.glob("*.lnk")
                    for p in it:
                        low_name = p.stem.lower()
                        if any(skip in low_name for skip in ("uninstall", "卸载", "readme", "help", "manual")):
                            continue
                        key = str(p)
                        found[key] = {
                            "kind": "app",
                            "name": p.stem,
                            "path": key,
                            "subtitle": _compact_path(key),
                            "ext": ".lnk",
                            "aliases": _aliases_for(p.stem),
                            "source": "apps",
                        }
                except OSError:
                    pass

        items = sorted(found.values(), key=lambda x: x["name"].lower())
        with self._lock:
            self._apps_cache = items
            self._apps_loaded_at = now
        return list(items)

    def reindex_files(self, *, max_files: int = 8000, max_depth: int = 4) -> dict[str, Any]:
        """Scan hot directories (Desktop/Documents/Downloads/extra) into local SQLite index."""
        with self._lock:
            if self._indexing:
                return self.status()
            self._indexing = True
        rows: list[tuple[str, str, str, str, str, float]] = []
        try:
            for base in self._hot_dirs():
                base_depth = len(base.parts)
                for dirpath, dirnames, filenames in os.walk(base):
                    cur = Path(dirpath)
                    depth = len(cur.parts) - base_depth
                    dirnames[:] = [
                        d for d in dirnames
                        if not d.startswith(".") and d not in _SKIP_DIRS and not d.endswith(".app")
                    ]
                    if depth > 0:
                        try:
                            mt = cur.stat().st_mtime
                        except OSError:
                            mt = 0.0
                        rows.append((str(cur), cur.name, cur.name.lower(), "folder", "", mt))
                    if depth >= max_depth:
                        dirnames[:] = []
                    for fn in filenames:
                        if fn.startswith(".") or fn == "Thumbs.db":
                            continue
                        fp = cur / fn
                        try:
                            mt = fp.stat().st_mtime
                        except OSError:
                            mt = 0.0
                        rows.append((str(fp), fn, fn.lower(), "file", fp.suffix.lower(), mt))
                        if len(rows) >= max_files:
                            break
                    if len(rows) >= max_files:
                        break
                if len(rows) >= max_files:
                    break

            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("DELETE FROM files")
                    conn.executemany(
                        "INSERT OR REPLACE INTO files (path, name, name_lower, kind, ext, mtime) VALUES (?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    conn.commit()
                    self._indexed_files_count = len(rows)
                    self._last_indexed_at = time.time()
                finally:
                    conn.close()
        finally:
            with self._lock:
                self._indexing = False
        self._scan_apps(force=True)
        return self.status()

    def ensure_background_index(self) -> None:
        if self._indexed_files_count > 0 or self._indexing:
            return
        threading.Thread(target=self.reindex_files, daemon=True).start()

    def _search_mdfind(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        if sys.platform != "darwin" or len(query.strip()) < 1:
            return []
        safe_q = query.strip().replace('"', "").replace("\\", "").replace("'", "")
        if not safe_q:
            return []
        try:
            proc = subprocess.run(
                ["mdfind", "-name", safe_q],
                capture_output=True,
                text=True,
                timeout=1.2,
                check=False,
            )
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        except Exception:
            return []

        home = str(Path.home())
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in lines:
            if raw in seen:
                continue
            if "/Library/" in raw or "/node_modules/" in raw or "/.git/" in raw or "/.Trash/" in raw:
                continue
            seen.add(raw)
            p = Path(raw)
            if p.suffix == ".app":
                continue
            is_dir = p.is_dir()
            bonus = 12.0 if raw.startswith((f"{home}/Desktop", f"{home}/Documents", f"{home}/Downloads")) else 0.0
            sc = _fuzzy_score(safe_q, p.name) + bonus
            out.append(
                {
                    "kind": "folder" if is_dir else "file",
                    "name": p.name,
                    "path": raw,
                    "subtitle": _compact_path(raw),
                    "ext": "" if is_dir else p.suffix.lower(),
                    "score": round(sc, 2),
                    "source": "mdfind",
                }
            )
            if len(out) >= limit * 2:
                break
        out.sort(key=lambda x: (-x["score"], len(x["path"])))
        return out[:limit]

    def _search_everything(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        if sys.platform != "win32" or not self._es_path:
            return []
        safe_q = query.strip()
        if not safe_q:
            return []
        try:
            kw: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
            proc = subprocess.run(
                [self._es_path, "-n", str(limit), safe_q],
                capture_output=True,
                text=True,
                timeout=1.2,
                check=False,
                **kw,
            )
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for raw in lines[:limit]:
            p = Path(raw)
            is_dir = p.is_dir()
            sc = _fuzzy_score(safe_q, p.name)
            out.append(
                {
                    "kind": "folder" if is_dir else "file",
                    "name": p.name,
                    "path": raw,
                    "subtitle": _compact_path(raw),
                    "ext": "" if is_dir else p.suffix.lower(),
                    "score": round(sc, 2),
                    "source": "everything",
                }
            )
        return out

    def _search_sqlite(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                if not q:
                    rows = conn.execute(
                        "SELECT path, name, kind, ext, mtime FROM files ORDER BY mtime DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT path, name, kind, ext, mtime FROM files WHERE name_lower LIKE ? ORDER BY mtime DESC LIMIT ?",
                        (f"%{q}%", limit * 2),
                    ).fetchall()
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            sc = _fuzzy_score(q, str(r["name"])) if q else 10.0
            out.append(
                {
                    "kind": str(r["kind"]),
                    "name": str(r["name"]),
                    "path": str(r["path"]),
                    "subtitle": _compact_path(str(r["path"])),
                    "ext": str(r["ext"]),
                    "score": round(sc, 2),
                    "source": "fts5",
                }
            )
        if q:
            out.sort(key=lambda x: (-x["score"], len(x["path"])))
        return out[:limit]

    def search(self, query: str = "", *, kind: str = "all", limit: int = 20) -> dict[str, Any]:
        """Search installed apps and local files/folders."""
        t0 = time.perf_counter()
        q = (query or "").strip()
        k = (kind or "all").strip().lower()
        lim = max(1, min(60, int(limit)))

        if self._indexed_files_count == 0 and not self.extra_dirs:
            self.ensure_background_index()

        results: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        # 1. Apps
        if k in ("all", "app", "apps"):
            apps = self._scan_apps()
            scored_apps: list[dict[str, Any]] = []
            for a in apps:
                sc = _fuzzy_score(q, a["name"], a.get("aliases") or ()) if q else 50.0
                if sc > 0:
                    scored_apps.append(
                        {
                            "kind": "app",
                            "name": a["name"],
                            "path": a["path"],
                            "subtitle": a["subtitle"],
                            "ext": a["ext"],
                            # Slightly prioritize apps on exact/prefix hits
                            "score": round(sc + (8.0 if q else 0.0), 2),
                            "source": "apps",
                        }
                    )
            scored_apps.sort(key=lambda x: (-x["score"], x["name"].lower()))
            app_quota = lim if k in ("app", "apps") else min(8, lim)
            for item in scored_apps[:app_quota]:
                seen_paths.add(item["path"])
                results.append(item)

        # 2. Files & Folders
        if k in ("all", "file", "files", "folder"):
            file_quota = max(4, lim - len(results)) if k == "all" else lim
            file_hits: list[dict[str, Any]] = []
            if q and not self.extra_dirs:
                if sys.platform == "darwin":
                    file_hits = self._search_mdfind(q, limit=file_quota)
                elif sys.platform == "win32" and self._es_path:
                    file_hits = self._search_everything(q, limit=file_quota)
            if len(file_hits) < file_quota:
                sq_hits = self._search_sqlite(q, limit=file_quota)
                existing = {h["path"] for h in file_hits}
                for h in sq_hits:
                    if h["path"] not in existing:
                        file_hits.append(h)
                        existing.add(h["path"])
            for item in file_hits:
                if item["path"] in seen_paths:
                    continue
                if k == "folder" and item["kind"] != "folder":
                    continue
                seen_paths.add(item["path"])
                results.append(item)

        if q:
            results.sort(key=lambda x: (-float(x.get("score") or 0.0), 0 if x["kind"] == "app" else 1, x["name"].lower()))
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "query": q,
            "kind": k,
            "elapsed_ms": elapsed_ms,
            "engine": self.engine_label(),
            "items": results[:lim],
        }

    def engine_label(self) -> str:
        if sys.platform == "darwin":
            return "Spotlight + 应用"
        if sys.platform == "win32" and self._es_path:
            return "Everything + 应用"
        return "本地索引 + 应用"

    def status(self) -> dict[str, Any]:
        return {
            "platform": sys.platform,
            "engine": self.engine_label(),
            "app_count": len(self._apps_cache),
            "indexed_files": self._indexed_files_count,
            "has_everything": bool(self._es_path),
            "indexing": self._indexing,
            "last_indexed_at": self._last_indexed_at,
        }

    @staticmethod
    def launch_item(path_str: str) -> dict[str, Any]:
        raw = str(path_str or "").strip()
        if not raw or not os.path.exists(raw):
            raise ValueError(f"路径不存在：{raw}")
        if sys.platform == "darwin":
            subprocess.Popen(["open", raw], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            os.startfile(raw)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", raw], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": raw}

    @staticmethod
    def reveal_item(path_str: str) -> dict[str, Any]:
        raw = str(path_str or "").strip()
        if not raw or not os.path.exists(raw):
            raise ValueError(f"路径不存在：{raw}")
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", raw], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{raw}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(Path(raw).parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": raw}
