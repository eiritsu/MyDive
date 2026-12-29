"""Persistent Session / Task History Store (v0.4.2).

Unifies task history, event-sourced JSONL session logs, resumable checkpoints,
and transparent disk-usage accounting under `~/.mydive/history/`.

Layout:
  ~/.mydive/history/
    index.sqlite                # fast queryable session metadata index
    sessions/<session_id>/
      events.jsonl              # append-only structured events (steps, tools, answer)
      artifacts/                # optional task output files
      cache/                    # optional per-session intermediate screenshots
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any


def _dir_stats(path: Path) -> tuple[int, int]:
    """Return `(file_count, total_bytes)` for a directory or single file."""
    if not path.exists():
        return (0, 0)
    if path.is_file():
        try:
            return (1, path.stat().st_size)
        except OSError:
            return (0, 0)
    files = 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            files += 1
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return (files, total)


def _fmt_bytes(n: int) -> str:
    val = max(0, int(n))
    if val >= 1024 * 1024 * 1024:
        return f"{val / (1024 ** 3):.2f} GB"
    if val >= 1024 * 1024:
        return f"{val / (1024 ** 2):.1f} MB"
    if val >= 1024:
        return f"{val / 1024:.1f} KB"
    return f"{val} B"


class SessionStore:
    """Thread-safe SQLite + JSONL persistent session & history store."""

    def __init__(self, root: Path | None = None) -> None:
        self.base_dir = Path(root) if root is not None else (Path.home() / ".mydive")
        self.history_dir = self.base_dir / "history"
        self.sessions_dir = self.history_dir / "sessions"
        self.db_path = self.history_dir / "index.sqlite"
        self._lock = threading.RLock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'drive',
                        route TEXT NOT NULL DEFAULT 'planner',
                        source TEXT NOT NULL DEFAULT 'desktop',
                        engine TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'done',
                        failed INTEGER NOT NULL DEFAULT 0,
                        started_at REAL NOT NULL DEFAULT 0,
                        ended_at REAL NOT NULL DEFAULT 0,
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        steps_count INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT '',
                        workspace TEXT NOT NULL DEFAULT '',
                        artifacts_json TEXT NOT NULL DEFAULT '[]',
                        bytes_size INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_ended ON sessions(ended_at DESC)")
                conn.commit()
            finally:
                conn.close()

    def session_dir(self, session_id: str) -> Path:
        safe = "".join(ch for ch in str(session_id or "") if ch.isalnum() or ch in ("-", "_"))[:64] or "unknown"
        return self.sessions_dir / safe

    def record_task_finish(self, task: dict[str, Any], summary: str, failed: bool) -> dict[str, Any]:
        """Persist a finished/stopped/failed task as a durable Session with events.jsonl."""
        sid = str(task.get("id") or f"s-{int(time.time() * 1000)}")
        sdir = self.session_dir(sid)
        with self._lock:
            sdir.mkdir(parents=True, exist_ok=True)
            started = float(task.get("started") or time.time())
            ended = float(task.get("ended") or time.time())
            duration_ms = max(0, int(round((ended - started) * 1000)))
            raw_steps = list(task.get("steps") or [])
            clean_steps = [
                {
                    "id": str(s.get("id") or ""),
                    "text": str(s.get("text") or ""),
                    "status": str(s.get("status") or "done"),
                }
                for s in raw_steps
                if str(s.get("text") or "").strip()
            ]
            artifacts = [str(a) for a in (task.get("artifacts") or []) if str(a).strip()]
            events_path = sdir / "events.jsonl"
            events: list[dict[str, Any]] = [
                {
                    "type": "session_start",
                    "ts": started,
                    "title": str(task.get("title") or ""),
                    "mode": str(task.get("mode") or "drive"),
                    "route": str(task.get("route") or "planner"),
                    "source": str(task.get("source") or "desktop"),
                    "engine": str(task.get("realtime_engine") or task.get("context_engine") or ""),
                    "model": str(task.get("planner_model") or ""),
                    "workspace": str(task.get("workspace") or ""),
                }
            ]
            for st in clean_steps:
                events.append({"type": "step", "ts": ended, **st})
            events.append(
                {
                    "type": "session_end",
                    "ts": ended,
                    "status": str(task.get("state") or ("error" if failed else "done")),
                    "failed": bool(failed),
                    "summary": str(summary or ""),
                    "artifacts": artifacts,
                }
            )
            with events_path.open("w", encoding="utf-8") as fh:
                for ev in events:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")

            _, bytes_size = _dir_stats(sdir)
            status = str(task.get("state") or ("error" if failed else "done"))
            if failed and status == "done":
                status = "error"
            engine = str(task.get("runner") or task.get("realtime_engine") or task.get("context_engine") or "")
            row = {
                "id": sid,
                "title": str(task.get("title") or "")[:400],
                "mode": str(task.get("mode") or "drive"),
                "route": str(task.get("route") or "planner"),
                "source": str(task.get("source") or "desktop"),
                "engine": engine[:80],
                "model": str(task.get("planner_model") or "")[:120],
                "status": status,
                "failed": 1 if failed else 0,
                "started_at": started,
                "ended_at": ended,
                "duration_ms": duration_ms,
                "steps_count": len(clean_steps),
                "summary": str(summary or "")[:4000],
                "workspace": str(task.get("workspace") or "")[:400],
                "artifacts_json": json.dumps(artifacts, ensure_ascii=False),
                "bytes_size": bytes_size,
            }
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sessions (
                        id, title, mode, route, source, engine, model, status, failed,
                        started_at, ended_at, duration_ms, steps_count, summary,
                        workspace, artifacts_json, bytes_size
                    ) VALUES (
                        :id, :title, :mode, :route, :source, :engine, :model, :status, :failed,
                        :started_at, :ended_at, :duration_ms, :steps_count, :summary,
                        :workspace, :artifacts_json, :bytes_size
                    )
                    """,
                    row,
                )
                conn.commit()
            finally:
                conn.close()
            return self._row_to_dict(row)

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            arts = json.loads(d.get("artifacts_json") or "[]")
            if not isinstance(arts, list):
                arts = []
        except Exception:
            arts = []
        return {
            "id": str(d["id"]),
            "title": str(d["title"]),
            "mode": str(d["mode"]),
            "route": str(d["route"]),
            "source": str(d["source"]),
            "engine": str(d["engine"]),
            "model": str(d["model"]),
            "status": str(d["status"]),
            "failed": bool(d["failed"]),
            "started_at": float(d["started_at"]),
            "ended_at": float(d["ended_at"]),
            "duration_ms": int(d["duration_ms"]),
            "steps_count": int(d["steps_count"]),
            "summary": str(d["summary"]),
            "workspace": str(d["workspace"]),
            "artifacts": arts,
            "bytes_size": int(d["bytes_size"]),
            "size_label": _fmt_bytes(int(d["bytes_size"])),
        }

    def list_sessions(
        self,
        *,
        q: str = "",
        status: str = "all",
        source: str = "all",
        limit: int = 80,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        q_clean = (q or "").strip()
        if q_clean:
            where.append("(title LIKE ? OR summary LIKE ? OR engine LIKE ? OR model LIKE ?)")
            like = f"%{q_clean}%"
            params.extend([like, like, like, like])
        st = (status or "all").strip().lower()
        if st == "done":
            where.append("failed = 0 AND status NOT IN ('stopped', 'error', 'max_turns', 'timeout')")
        elif st == "stopped":
            where.append("status IN ('stopped', 'max_turns', 'timeout') AND failed = 0")
        elif st == "error":
            where.append("(failed = 1 OR status = 'error')")
        src = (source or "all").strip().lower()
        if src in ("desktop", "voice", "mcp"):
            where.append("source = ?")
            params.append(src)
        sql = "SELECT * FROM sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ended_at DESC, started_at DESC LIMIT ? OFFSET ?"
        params.extend([max(1, min(300, int(limit))), max(0, int(offset))])
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        return [self._row_to_dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (str(session_id),)).fetchone()
            finally:
                conn.close()
            if row is None:
                return None
            out = self._row_to_dict(row)
            events: list[dict[str, Any]] = []
            steps: list[dict[str, Any]] = []
            ev_file = self.session_dir(out["id"]) / "events.jsonl"
            if ev_file.is_file():
                try:
                    for ln in ev_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                        ln = ln.strip()
                        if not ln:
                            continue
                        ev = json.loads(ln)
                        events.append(ev)
                        if ev.get("type") == "step":
                            steps.append({
                                "id": str(ev.get("id") or ""),
                                "text": str(ev.get("text") or ""),
                                "status": str(ev.get("status") or "done"),
                            })
                except Exception:
                    pass
            out["steps"] = steps
            out["events"] = events
            return out

    def delete_session(self, session_id: str) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "freed_bytes": 0}
        with self._lock:
            sdir = self.session_dir(sid)
            _, freed = _dir_stats(sdir)
            if sdir.exists():
                shutil.rmtree(sdir, ignore_errors=True)
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
                deleted = cur.rowcount > 0
                conn.commit()
            finally:
                conn.close()
            return {"ok": deleted or freed > 0, "id": sid, "freed_bytes": freed, "freed_label": _fmt_bytes(freed)}

    def disk_breakdown(self) -> dict[str, Any]:
        """Transparent storage breakdown across session history, runtime caches, and temp files."""
        with self._lock:
            sess_files, sess_bytes = _dir_stats(self.sessions_dir)
            db_files, db_bytes = _dir_stats(self.db_path)
            sessions_total_bytes = sess_bytes + db_bytes
            sessions_total_files = sess_files + db_files

            cache_files = 0
            cache_bytes = 0
            for sub in ("runs", "screenshots", "captures"):
                f, b = _dir_stats(self.base_dir / sub)
                cache_files += f
                cache_bytes += b
            for name in ("tasks.sqlite", "tasks.sqlite-wal", "tasks.sqlite-shm"):
                f, b = _dir_stats(self.base_dir / name)
                cache_files += f
                cache_bytes += b
            # Per-session cache subdirs (if any)
            if self.sessions_dir.is_dir():
                for cdir in self.sessions_dir.glob("*/cache"):
                    f, b = _dir_stats(cdir)
                    cache_files += f
                    cache_bytes += b
            tmp = Path(tempfile.gettempdir())
            for pattern in ("mydive_*.jpg", "mydive_*.jpeg", "mydive_*.png", "mydive_*.wav"):
                for p in tmp.glob(pattern):
                    if p.is_file():
                        cache_files += 1
                        try:
                            cache_bytes += p.stat().st_size
                        except OSError:
                            pass

            conn = self._connect()
            try:
                cnt = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            finally:
                conn.close()

            total_bytes = sessions_total_bytes + cache_bytes
            total_files = sessions_total_files + cache_files
            return {
                # Legacy compatibility fields
                "files": total_files,
                "bytes": total_bytes,
                # Detailed v0.4.2 transparent breakdown
                "session_count": cnt,
                "total_bytes": total_bytes,
                "total_label": _fmt_bytes(total_bytes),
                "sessions_bytes": sessions_total_bytes,
                "sessions_label": _fmt_bytes(sessions_total_bytes),
                "cache_bytes": cache_bytes,
                "cache_label": _fmt_bytes(cache_bytes),
                "cache_files": cache_files,
            }

    def clear(self, *, scope: str = "all") -> dict[str, Any]:
        """Clear either `'cache_only'` (keep text sessions) or `'all'` (sessions + caches)."""
        sc = (scope or "all").strip().lower()
        removed_files = 0
        freed_bytes = 0

        def _rm_file(p: Path) -> None:
            nonlocal removed_files, freed_bytes
            try:
                sz = p.stat().st_size
                p.unlink()
                removed_files += 1
                freed_bytes += sz
            except OSError:
                pass

        with self._lock:
            for sub in ("runs", "screenshots", "captures"):
                d = self.base_dir / sub
                if d.is_dir():
                    for p in list(d.rglob("*")):
                        if p.is_file():
                            _rm_file(p)
                    for p in sorted(d.rglob("*"), reverse=True):
                        if p.is_dir():
                            shutil.rmtree(p, ignore_errors=True)
            for name in ("tasks.sqlite", "tasks.sqlite-wal", "tasks.sqlite-shm"):
                p = self.base_dir / name
                if p.is_file():
                    _rm_file(p)
            tmp = Path(tempfile.gettempdir())
            for pattern in ("mydive_*.jpg", "mydive_*.jpeg", "mydive_*.png", "mydive_*.wav"):
                for p in tmp.glob(pattern):
                    if p.is_file():
                        _rm_file(p)
            if self.sessions_dir.is_dir():
                for cdir in list(self.sessions_dir.glob("*/cache")):
                    f, b = _dir_stats(cdir)
                    shutil.rmtree(cdir, ignore_errors=True)
                    removed_files += f
                    freed_bytes += b

            if sc != "cache_only":
                if self.sessions_dir.is_dir():
                    f, b = _dir_stats(self.sessions_dir)
                    shutil.rmtree(self.sessions_dir, ignore_errors=True)
                    self.sessions_dir.mkdir(parents=True, exist_ok=True)
                    removed_files += f
                    freed_bytes += b
                conn = self._connect()
                try:
                    conn.execute("DELETE FROM sessions")
                    conn.commit()
                    conn.execute("VACUUM")
                finally:
                    conn.close()

        return {
            "ok": True,
            "scope": "cache_only" if sc == "cache_only" else "all",
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "freed_label": _fmt_bytes(freed_bytes),
        }
