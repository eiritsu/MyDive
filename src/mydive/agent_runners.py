"""No-Mouse-First Work Routers: Embedded Pi Coding Runner + Image/Photoshop Router (v0.4.2).

Routes high-level engineering and media requests away from brittle GUI clicks:
- Coding tasks -> Embedded official `@mariozechner/pi-coding-agent` SDK (default),
  or optional external `claude` / `codex` CLI, with automatic project directory creation
  and VS Code / Cursor workspace opening.
- Image tasks -> Instant local Pillow / macOS `sips` for pixel ops, built-in AI Image
  API (OpenAI Images / Gemini / compatible custom channel / ComfyUI) for generation &
  semantic editing, or local Adobe Photoshop when explicitly requested or for `.psd`.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .extensions import (
    EXTENSION_DEFAULTS,
    detect_extensions,
    detect_ides,
    detect_photoshop,
    find_embedded_pi,
    list_skills,
    pi_agent_dir,
    read_memory,
    sync_pi_models_config,
)


_CODING_RE = re.compile(
    r"(?:"
    r"(?:开发|编写|写一个|写个|写一份|创建一个|新建一个|建一个|建个|搭建|做一个|做一份|制作一个|制作一份|实现一个|生成一个|生成一份|生成)\s*(?:[\w\u4e00-\u9fff.\s-]{0,28})?(?:程序|项目|工程|应用|网页|网站|页面|小游戏|脚本|工具|接口|服务|爬虫|代码|app|web|api|cli|react|vue|next\.?js|python|node|word\s*(?:文档|文件)?|excel\s*(?:表格|文件)?|ppt\s*(?:文档|文件|幻灯片)?|powerpoint|pdf\s*(?:文档|文件)?|markdown\s*(?:文档|文件)?|文档|表格|报告|幻灯片|演示文稿|周报|日报|简历|合同|方案|(?:py|js|ts|tsx|jsx|go|rs|java|cpp|c|sh|html|css|json|yaml|md|txt|rtf|docx|xlsx|pptx|csv|pdf)\s*文件|\.(?:py|js|ts|tsx|jsx|go|rs|java|cpp|sh|html|css|md|txt|rtf|docx|xlsx|pptx|csv|pdf))"
    r"|(?:用|使用)\s*(?:pi|claude\s*code|codex)\b"
    r"|(?:用|使用)\s*(?:vscode|vs\s*code|cursor)\s*(?:来|帮我)?(?:写|改|开发|重构|修复|分析|调试|创建|生成)"
    r"|(?:重构|调试|修复|审查)(?:这个|当前)?(?:代码|项目|仓库|脚本|bug)"
    r")",
    re.I,
)

_IMAGE_GEN_RE = re.compile(
    r"(?:"
    r"(?:生图|画一张|画个|生成一张|生成图片|生成一张图|作画|绘制一张|帮我画|ai\s*生图|ai\s*修图)"
    r"|(?:(?:把|将|给)?(?:这张|这张图|图片|照片).*?(?:改图|重绘|换背景|去背景|抠图|转成|转换为|压缩|缩小|放大|裁剪|裁切|旋转|灰度|黑白|调亮|调整大小|resize|crop|compress))"
    r"|(?:用\s*(?:ps|photoshop)\s*(?:打开|修|改|处理|编辑))"
    r")",
    re.I,
)

_PS_EXPLICIT_RE = re.compile(r"(?:\b(?:ps|photoshop)\b|\.psd\b|用\s*ps)", re.I)
_PIXEL_OP_RE = re.compile(
    r"(?:裁剪|裁切|缩放|缩小|放大|调整大小|压缩|转成|转换为|旋转|灰度|黑白|resize|crop|compress|convert|rotate|grayscale)",
    re.I,
)
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif", ".psd", ".svg", ".heic"}
_DOC_EXTS = {
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".pptx",
    ".ppt",
    ".pdf",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
    ".pages",
    ".numbers",
    ".key",
    ".csv",
    ".epub",
}
_TEXT_DOC_EXTS = {".md", ".txt"}
_CODE_EXTS = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".swift",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".rb",
    ".php",
    ".sh",
    ".zsh",
    ".ps1",
    ".html",
    ".css",
    ".scss",
    ".vue",
    ".svelte",
    ".sql",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
}
_FILE_EXT_RE = re.compile(r"\.[a-z0-9]{1,8}$", re.I)
_DOC_TASK_RE = re.compile(
    r"(?:"
    r"\b(?:word|excel|ppt|powerpoint|pdf|docx|xlsx|pptx|csv|rtf|markdown|txt)\b"
    r"|\.(?:docx?|xlsx?|pptx?|pdf|rtf|csv|md|txt|epub)\b"
    r"|(?:word|excel|ppt|pdf|markdown)\s*(?:文档|表格|文件|报告|幻灯片)"
    r"|(?:写|生成|做|制作|创建)(?:一份|一个|个)?[\w\u4e00-\u9fff-]{0,12}(?:文档|报告|表格|合同|简历|方案|幻灯片|演示文稿|周报|日报|总结|文本文件)"
    r")",
    re.I,
)
_SKIP_SCAN_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist", "build"}


def is_document_task(prompt: str) -> bool:
    """Return True when the user prompt asks to produce an Office/PDF/document artifact."""
    return bool(_DOC_TASK_RE.search(prompt or ""))


def extract_paths_from_prompt(text: str) -> list[str]:
    """Extract existing local file/directory paths referenced in `[本地参考路径]` or inline."""
    out: list[str] = []
    seen: set[str] = set()
    for ln in (text or "").splitlines():
        m = re.match(r"^\s*-\s+((?:/|[A-Za-z]:[\\/]).+)$", ln.strip())
        if m:
            p = m.group(1).strip().strip("`\"'")
            if p not in seen and os.path.exists(p):
                seen.add(p)
                out.append(p)
    for m in re.finditer(r"((?:/Users/|/Applications/|/tmp/|[A-Za-z]:[\\/])[^\s\"'`<>|]+)", text or ""):
        p = m.group(1).rstrip(".,;:!?，。！？）)`\"'")
        if p not in seen and os.path.exists(p):
            seen.add(p)
            out.append(p)
    return out


def classify_work_intent(text: str, settings: dict[str, Any] | None = None) -> str:
    """Classify a task into `'coding'`, `'image'`, or `'desktop'` (GUI/browser default)."""
    raw = (text or "").strip()
    if not raw:
        return "desktop"
    # Explicit GUI/chat/browser operations stay on the desktop lane
    if re.search(r"(?:微信|飞书|钉钉|群聊|聊天记录|发消息|浏览器|百度|谷歌|google|bing|微博|抖音|淘宝|京东)", raw, re.I):
        if not re.search(r"(?:用\s*(?:pi|claude\s*code|codex)|开发一个|写一个.*(?:程序|脚本|项目))", raw, re.I):
            return "desktop"
    if _IMAGE_GEN_RE.search(raw):
        return "image"
    if _CODING_RE.search(raw):
        return "coding"
    return "desktop"


def resolve_project_workspace(prompt: str, settings: dict[str, Any], *, explicit_dir: str = "", project_name: str = "") -> Path:
    """Determine and prepare the working directory for a coding or document task."""
    if explicit_dir.strip():
        target = Path(explicit_dir.strip()).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        return target

    # Check attached existing directories in prompt
    for ref in extract_paths_from_prompt(prompt):
        rp = Path(ref)
        if rp.is_dir():
            return rp
        if rp.is_file():
            return rp.parent

    # Detect explicit Chinese/English location hints
    base: Path
    if re.search(r"(?:在|到)?\s*(?:桌面|desktop)", prompt, re.I):
        base = Path.home() / "Desktop"
    elif re.search(r"(?:在|到)?\s*(?:文档|documents)", prompt, re.I):
        base = Path.home() / "Documents"
    elif re.search(r"(?:在|到)?\s*(?:下载|downloads)", prompt, re.I):
        base = Path.home() / "Downloads"
    elif str(settings.get("coding_workspace_dir") or "").strip():
        base = Path(str(settings["coding_workspace_dir"]).strip()).expanduser()
    else:
        base = Path.home() / "Desktop"

    # Explicit subfolder named right after Desktop/Documents/Downloads (e.g. "桌面 win_test_demo 目录")
    m_sub = re.search(
        r"(?:桌面|desktop|文档|documents|下载|downloads)\s*(?:的|里|下|中)?\s*[「『\"']?([\w\u4e00-\u9fff.-]{1,40})[」』\"']?\s*(?:目录|文件夹)",
        prompt,
        re.I,
    )
    if m_sub:
        cand = m_sub.group(1).strip()
        if cand and cand not in ("一个", "个", "测试", "新", "新建", "创建") and not _FILE_EXT_RE.search(cand):
            target = base / cand
            target.mkdir(parents=True, exist_ok=True)
            return target

    # Derive a clean subfolder name when creating a new project; never mistake a filename
    # (e.g. `report.docx` or `test.py`) for a folder name, and never create a spurious
    # `mydive-project-*` folder for document tasks or explicit directory-creation prompts.
    if project_name.strip():
        slug = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", project_name.strip()).strip("-")
        if slug and not _FILE_EXT_RE.search(slug):
            target = base / slug
            target.mkdir(parents=True, exist_ok=True)
            return target

    m_dir_name = re.search(
        r"(?:目录|文件夹|项目|工程)\s*(?:名叫|名为|叫|命名为|为)\s*[「『\"']?([\w\u4e00-\u9fff.-]{1,36})[」』\"']?",
        prompt,
    )
    if m_dir_name:
        cand = m_dir_name.group(1).strip()
        if cand and not _FILE_EXT_RE.search(cand):
            target = base / cand
            target.mkdir(parents=True, exist_ok=True)
            return target

    if not is_document_task(prompt):
        m_name = re.search(
            r"(?:名叫|名为|叫|命名为)\s*[「『\"']?([\w\u4e00-\u9fff.-]{2,32})[」』\"']?(?!\s*的?\s*(?:文件|文档|表格|报告|脚本|代码|图片))",
            prompt,
        )
        if m_name:
            cand = m_name.group(1).strip()
            if cand and not _FILE_EXT_RE.search(cand):
                target = base / cand
                target.mkdir(parents=True, exist_ok=True)
                return target

    if is_document_task(prompt) or re.search(r"(?:创建|新建|建)(?:一个|个)?[\w\u4e00-\u9fff-]{0,8}(?:目录|文件夹)", prompt):
        base.mkdir(parents=True, exist_ok=True)
        return base

    slug = f"mydive-project-{time.strftime('%m%d-%H%M')}"
    target = base / slug
    target.mkdir(parents=True, exist_ok=True)
    return target


def _has_windows_file_handler(suffix: str) -> bool:
    """Return True if Windows has a Win32 exe or UWP app registered to open `suffix` (prevents 'Open With' popup)."""
    if sys.platform != "win32" or not suffix:
        return True
    try:
        import ctypes

        ASSOCF_NOTRUNCATE = 0x20
        ASSOCSTR_EXECUTABLE = 2
        ASSOCSTR_APPID = 17
        shlwapi = ctypes.windll.shlwapi  # type: ignore[attr-defined]
        for query_type in (ASSOCSTR_EXECUTABLE, ASSOCSTR_APPID):
            buf = ctypes.create_unicode_buffer(512)
            size = ctypes.c_uint32(len(buf))
            hr = shlwapi.AssocQueryStringW(
                ASSOCF_NOTRUNCATE,
                query_type,
                suffix,
                "open",
                buf,
                ctypes.byref(size),
            )
            val = buf.value.strip()
            if hr == 0 and val and "openwith" not in val.lower():
                return True
        return False
    except Exception:
        return False


def open_with_default_app(target: Path) -> bool:
    """Open a file or folder with the operating system's default application if installed (never raises)."""
    try:
        if not target.exists():
            return False
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if sys.platform == "win32":
            if target.is_file() and not _has_windows_file_handler(target.suffix.lower()):
                return False
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def open_in_ide(workspace: Path, settings: dict[str, Any]) -> str | None:
    """Open `workspace` in VS Code or Cursor if configured and installed. Never raises if missing."""
    pref = str(settings.get("coding_ide") or "auto").strip().lower()
    if pref == "none" or not settings.get("coding_auto_open_ide", True):
        return None
    ides = detect_ides()
    order = ["vscode", "cursor"] if pref == "auto" else [pref]
    for key in order:
        info = ides.get(key) or {}
        if not info.get("installed"):
            continue
        try:
            if sys.platform == "darwin" and info.get("app"):
                subprocess.Popen(["open", "-a", info["app"], str(workspace)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return key
            if info.get("cli"):
                kw: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
                subprocess.Popen([info["cli"], str(workspace)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                return key
            if info.get("app"):
                kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
                subprocess.Popen([info["app"], str(workspace)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                return key
        except Exception:
            continue
    return None


def _generic_user_roots() -> set[Path]:
    home = Path.home()
    roots: set[Path] = set()
    for p in (home, home / "Desktop", home / "Documents", home / "Downloads"):
        try:
            roots.add(p.resolve())
        except Exception:
            roots.add(p)
    return roots


def _snapshot_workspace(ws: Path) -> dict[Path, tuple[bool, int]]:
    """Capture a lightweight mtime snapshot of immediate entries (and 1 level down if non-generic)."""
    snap: dict[Path, tuple[bool, int]] = {}
    if not ws.is_dir():
        return snap
    try:
        ws_res = ws.resolve()
    except Exception:
        ws_res = ws
    deep = ws_res not in _generic_user_roots()
    try:
        for entry in ws.iterdir():
            if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
                continue
            try:
                st = entry.stat()
                is_dir = entry.is_dir()
                snap[entry] = (is_dir, st.st_mtime_ns)
                if deep and is_dir:
                    for sub in entry.iterdir():
                        if sub.name.startswith(".") or sub.name in _SKIP_SCAN_DIRS:
                            continue
                        try:
                            sst = sub.stat()
                            snap[sub] = (sub.is_dir(), sst.st_mtime_ns)
                        except OSError:
                            continue
            except OSError:
                continue
    except OSError:
        pass
    return snap


def _collect_run_outputs(
    ws: Path,
    before_snap: dict[Path, tuple[bool, int]],
    run_started: float,
    touched_paths: list[Path],
    summary: str,
) -> tuple[list[Path], list[Path]]:
    """Collect newly created or modified files and directories produced during the run."""
    files: list[Path] = []
    dirs: list[Path] = []
    seen_f: set[Path] = set()
    seen_d: set[Path] = set()

    def _add_file(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp not in seen_f and p.is_file():
            seen_f.add(rp)
            files.append(p)

    def _add_dir(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp not in seen_d and p.is_dir():
            seen_d.add(rp)
            dirs.append(p)

    def _walk_recent(root_dir: Path, depth: int = 2) -> None:
        if depth <= 0:
            return
        try:
            for child in root_dir.iterdir():
                if child.name.startswith(".") or child.name in _SKIP_SCAN_DIRS:
                    continue
                try:
                    st = child.stat()
                except OSError:
                    continue
                if child.is_file() and st.st_mtime >= run_started:
                    _add_file(child)
                elif child.is_dir():
                    if st.st_mtime >= run_started:
                        _add_dir(child)
                    _walk_recent(child, depth - 1)
        except OSError:
            pass

    # 1. Explicit tool-touched paths captured from runner JSON events
    for p in touched_paths:
        if p.is_file():
            _add_file(p)
        elif p.is_dir():
            _add_dir(p)

    # 2. Filesystem diff under ws compared to pre-run snapshot
    if ws.is_dir():
        try:
            for entry in ws.iterdir():
                if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                prev = before_snap.get(entry)
                is_new = prev is None
                is_mod = prev is not None and st.st_mtime_ns != prev[1]
                if entry.is_file():
                    if is_new or is_mod:
                        _add_file(entry)
                elif entry.is_dir():
                    if is_new:
                        _add_dir(entry)
                        _walk_recent(entry, depth=2)
                    elif is_mod:
                        _walk_recent(entry, depth=2)
        except OSError:
            pass

    # 3. Existing paths mentioned in runner summary
    for raw in extract_paths_from_prompt(summary):
        p = Path(raw)
        if p.is_file():
            _add_file(p)
        elif p.is_dir():
            _add_dir(p)

    return files, dirs


def _resolve_post_run_action(
    prompt: str,
    ws: Path,
    created_files: list[Path],
    created_dirs: list[Path],
) -> tuple[str, Path | None, Path, list[str]]:
    """Decide what to open after a task finishes: `(kind, open_target, result_workspace, artifacts)`.

    - Office/PDF/document outputs -> `kind="document"`, open the generated file with the OS default app (never VS Code).
    - Code projects -> `kind="code"`, open the actual result project directory (or single loose file) in IDE.
    """
    doc_files = [p for p in created_files if p.suffix.lower() in _DOC_EXTS]
    code_files = [p for p in created_files if p.suffix.lower() in _CODE_EXTS]
    text_doc_files = [p for p in created_files if p.suffix.lower() in _TEXT_DOC_EXTS]
    img_files = [p for p in created_files if p.suffix.lower() in _IMG_EXTS]

    # Document / Office artifacts always open in the OS default document app, even if Pi wrote a helper `.py` script
    if doc_files:
        primary = doc_files[0]
        artifacts = [str(p) for p in doc_files]
        return ("document", primary, primary.parent, artifacts)

    if is_document_task(prompt) and text_doc_files and not code_files:
        primary = text_doc_files[0]
        artifacts = [str(p) for p in text_doc_files]
        return ("document", primary, primary.parent, artifacts)

    if img_files and not code_files:
        primary = img_files[0]
        artifacts = [str(p) for p in img_files]
        return ("document", primary, primary.parent, artifacts)

    # Code / engineering tasks: find the real project directory containing the created outputs
    generic = _generic_user_roots()
    primary_files = code_files or created_files
    artifacts = [str(p) for p in primary_files[:12]]

    result_dir: Path | None = None
    if primary_files:
        parents = []
        for f in primary_files:
            try:
                parents.append(f.parent.resolve())
            except Exception:
                parents.append(f.parent)
        try:
            common = Path(os.path.commonpath([str(p) for p in parents]))
        except ValueError:
            common = parents[0]
        if common not in generic:
            result_dir = common
        else:
            # Prefer a newly created non-generic directory that contains outputs
            non_gen_parents = [p for p in parents if p not in generic]
            if non_gen_parents:
                result_dir = non_gen_parents[0]
            elif len(created_dirs) == 1:
                result_dir = created_dirs[0]

    if result_dir is None and created_dirs:
        non_gen_dirs = [d for d in created_dirs if d.resolve() not in generic]
        if non_gen_dirs:
            result_dir = non_gen_dirs[0]

    try:
        ws_res = ws.resolve()
    except Exception:
        ws_res = ws

    if result_dir is not None:
        return ("code", result_dir, result_dir, artifacts)

    if ws_res not in generic:
        return ("code", ws, ws, artifacts)

    # Single loose code file directly on bare Desktop/Documents/Downloads -> open that file in IDE instead of entire Desktop
    if len(primary_files) == 1:
        return ("code", primary_files[0], primary_files[0].parent, artifacts)

    return ("none", None, ws, artifacts)


def _open_post_run_result(
    prompt: str,
    ws: Path,
    before_snap: dict[Path, tuple[bool, int]],
    run_started: float,
    touched_paths: list[Path],
    summary: str,
    settings: dict[str, Any],
    on_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Open the actual result in the appropriate app (default OS app for docs, IDE for code)."""
    created_files, created_dirs = _collect_run_outputs(ws, before_snap, run_started, touched_paths, summary)
    kind, open_target, result_ws, artifacts = _resolve_post_run_action(prompt, ws, created_files, created_dirs)

    opened_ide = ""
    opened_app = ""
    auto_open = bool(settings.get("coding_auto_open_ide", True)) and str(settings.get("coding_ide") or "auto").strip().lower() != "none"

    if kind == "document" and open_target is not None:
        if auto_open and open_with_default_app(open_target):
            opened_app = "default"
            if on_step:
                on_step(f"已用系统默认软件打开：{open_target.name}")
    elif kind == "code" and open_target is not None:
        ide = open_in_ide(open_target, settings)
        if ide:
            opened_ide = ide
            opened_app = ide
            if on_step:
                label = "文件" if open_target.is_file() else "项目目录"
                on_step(f"已在 {ide.upper()} 中打开{label}：{open_target}")

    return {
        "workspace": str(result_ws),
        "opened_ide": opened_ide,
        "opened_app": opened_app,
        "opened_target": str(open_target) if open_target else "",
        "artifacts": artifacts,
    }


def _extract_pi_event_text(ev: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Parse one JSONL line from official `pi --mode json` into `(step_note, assistant_text, error_msg)`."""
    etype = str(ev.get("type") or "")
    if etype == "tool_execution_start":
        tname = str(ev.get("toolName") or ev.get("tool") or "tool")
        args = ev.get("args") or {}
        detail = ""
        if isinstance(args, dict):
            detail = str(args.get("path") or args.get("command") or args.get("file_path") or "")[:80]
        return (f"Pi 调用 {tname}{': ' + detail if detail else ''}", None, None)
    if etype == "auto_retry_start":
        att = ev.get("attempt") or 1
        err = str(ev.get("errorMessage") or "上游请求失败")[:100]
        return (f"Pi 第 {att} 次重试：{err}", None, err)
    if etype in ("message_end", "turn_end"):
        msg = ev.get("message") or {}
        if msg.get("role") == "assistant":
            if msg.get("stopReason") == "error" or msg.get("errorMessage"):
                err = str(msg.get("errorMessage") or "模型调用返回错误")[:240]
                return (None, None, err)
            parts = []
            for blk in msg.get("content") or []:
                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                    parts.append(str(blk["text"]))
            if parts:
                return (None, "\n".join(parts).strip(), None)
    return (None, None, None)


def _run_subprocess_stream(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    parser: Callable[[dict[str, Any]], tuple[str | None, str | None, str | None]],
    on_step: Callable[[str], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout_s: int = 300,
) -> tuple[str, bool, int]:
    kw: dict[str, Any] = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kw,
    )
    stderr_lines: list[str] = []
    done_ev = threading.Event()

    def _drain_err() -> None:
        assert proc.stderr is not None
        for ln in proc.stderr:
            if len(stderr_lines) < 40:
                stderr_lines.append(ln.rstrip())

    def _cancel_watch() -> None:
        if cancel_event is None:
            return
        while not done_ev.is_set():
            if cancel_event.wait(0.15):
                try:
                    proc.terminate()
                except Exception:
                    pass
                return

    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_err.start()
    t_cancel = threading.Thread(target=_cancel_watch, daemon=True)
    t_cancel.start()

    last_text = ""
    last_error = ""
    plain_lines: list[str] = []
    deadline = time.monotonic() + max(15, timeout_s)
    assert proc.stdout is not None
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                return ("任务已取消", True, -1)
            if time.monotonic() > deadline:
                proc.terminate()
                return (f"编程引擎执行超时（{timeout_s}s）", True, -2)
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            s = line.strip()
            if not s:
                continue
            if s.startswith("{"):
                try:
                    ev = json.loads(s)
                    if on_event:
                        try:
                            on_event(ev)
                        except Exception:
                            pass
                    step, txt, err = parser(ev)
                    if step and on_step:
                        on_step(step)
                    if txt:
                        last_text = txt
                        last_error = ""
                    elif err:
                        last_error = err
                except Exception:
                    plain_lines.append(s)
            else:
                plain_lines.append(s)
        rc = proc.wait(timeout=10)
    finally:
        done_ev.set()
        if proc.poll() is None:
            proc.kill()
        t_err.join(timeout=1.0)
        t_cancel.join(timeout=0.5)

    out_text = last_text or "\n".join(plain_lines[-12:]).strip()
    if rc != 0 or (last_error and not last_text):
        err_tail = last_error or "\n".join(stderr_lines[-6:]).strip()
        msg = err_tail or out_text or f"子进程退出码 {rc}"
        return (msg, True, rc if rc != 0 else 1)
    return (out_text or "已完成工程任务。", False, rc)


def _has_windows_git_bash() -> bool:
    if sys.platform != "win32":
        return True
    if shutil.which("bash"):
        return True
    for p in (
        Path("C:/Program Files/Git/bin/bash.exe"),
        Path("C:/Program Files/Git/usr/bin/bash.exe"),
        Path("C:/Program Files (x86)/Git/bin/bash.exe"),
    ):
        if p.is_file():
            return True
    return False


_WIN_SHELL_EXT_JS = r'''import { spawn } from "node:child_process";

export default function (pi) {
  pi.registerTool({
    name: "bash",
    label: "PowerShell",
    description: "Execute a command on Windows via PowerShell (UTF-8, bundled python is on PATH).",
    promptSnippet: "Run Windows PowerShell commands (python is available on PATH)",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string", description: "PowerShell command to execute" },
        timeout: { type: "number", description: "Timeout in seconds (optional)" },
      },
      required: ["command"],
    },
    async execute(_id, params, signal, _onUpdate, ctx) {
      const cmd = String(params?.command || "");
      const timeoutMs = Math.max(5, Math.min(300, Number(params?.timeout) || 60)) * 1000;
      const wrapped = `[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; ${cmd}`;
      return await new Promise((resolve) => {
        const proc = spawn("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", wrapped], {
          cwd: ctx?.cwd || process.cwd(),
          env: process.env,
          windowsHide: true,
        });
        let out = "";
        let err = "";
        const timer = setTimeout(() => { try { proc.kill(); } catch {} }, timeoutMs);
        if (signal) signal.addEventListener("abort", () => { try { proc.kill(); } catch {} }, { once: true });
        proc.stdout.on("data", (d) => { out += d.toString("utf8"); });
        proc.stderr.on("data", (d) => { err += d.toString("utf8"); });
        proc.on("close", (code) => {
          clearTimeout(timer);
          const combined = (out + (err ? `\n${err}` : "")).trim() || `(exit code ${code ?? 0})`;
          resolve({
            content: [{ type: "text", text: combined.slice(0, 32000) }],
            isError: Boolean(code && code !== 0),
          });
        });
        proc.on("error", (e) => {
          clearTimeout(timer);
          resolve({ content: [{ type: "text", text: String(e) }], isError: true });
        });
      });
    },
  });
}
'''


def _ensure_win_shell_extension() -> Path:
    ext_file = pi_agent_dir() / "win_shell_ext.mjs"
    ext_file.write_text(_WIN_SHELL_EXT_JS, encoding="utf-8")
    return ext_file


def run_coding_task(
    prompt: str,
    settings: dict[str, Any],
    *,
    workspace: str = "",
    project_name: str = "",
    runner: str = "",
    session_id: str = "",
    on_step: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a coding/engineering task using Embedded Pi SDK (default) or external CLI."""
    s = {**EXTENSION_DEFAULTS, **(settings or {})}
    chosen = (runner or str(s.get("coding_runner") or "pi")).strip().lower()
    if re.search(r"\bclaude\s*code\b", prompt, re.I):
        chosen = "claude"
    elif re.search(r"\bcodex\b", prompt, re.I):
        chosen = "codex"
    elif re.search(r"\bpi\b", prompt, re.I):
        chosen = "pi"

    ws = resolve_project_workspace(prompt, s, explicit_dir=workspace, project_name=project_name)
    if on_step:
        on_step(f"工作目录就绪：{ws}")

    before_snap = _snapshot_workspace(ws)
    run_started = time.time() - 0.5
    touched_paths: list[Path] = []

    def _record_touched(raw_path: Any) -> None:
        raw = str(raw_path or "").strip()
        if not raw:
            return
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = ws / p
        touched_paths.append(p)

    def _on_pi_event(ev: dict[str, Any]) -> None:
        if ev.get("type") == "tool_execution_start":
            tname = str(ev.get("toolName") or ev.get("tool") or "").lower()
            args = ev.get("args") or {}
            if isinstance(args, dict) and tname in ("write", "edit", "write_file", "edit_file"):
                _record_touched(args.get("path") or args.get("file_path"))

    def _on_claude_event(ev: dict[str, Any]) -> None:
        if ev.get("type") == "assistant":
            msg = ev.get("message") or {}
            for blk in msg.get("content") or []:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    tname = str(blk.get("name") or "").lower()
                    inp = blk.get("input") or {}
                    if isinstance(inp, dict) and tname in ("write", "edit", "multiedit"):
                        _record_touched(inp.get("file_path") or inp.get("path"))

    ext = detect_extensions(s)
    env = os.environ.copy()
    mem = read_memory().strip()

    # 1. Embedded Official Pi SDK (`@mariozechner/pi-coding-agent`)
    if chosen == "pi":
        pi_info = find_embedded_pi()
        if not pi_info["installed"]:
            chosen = "builtin"
        else:
            synced = sync_pi_models_config(s)
            env["PI_CODING_AGENT_DIR"] = str(pi_agent_dir())
            env["PI_OFFLINE"] = "1"
            if sys.platform == "win32":
                py_dir = str(Path(sys.executable).resolve().parent)
                cur_path = env.get("PATH") or env.get("Path") or ""
                if py_dir.lower() not in cur_path.lower():
                    env["PATH"] = f"{py_dir}{os.pathsep}{cur_path}" if cur_path else py_dir
            if any(env.get(k) for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY")):
                env["NODE_USE_ENV_PROXY"] = "1"
            if pi_info["run_as_node"]:
                env["ELECTRON_RUN_AS_NODE"] = "1"
            thinking_pref = str(s.get("coding_thinking") or "").strip().lower()
            if not thinking_pref:
                eff = str(s.get("reasoning_effort") or "none").strip().lower()
                thinking_pref = "off" if eff in ("", "none") else eff
            if thinking_pref not in ("off", "minimal", "low", "medium", "high", "xhigh"):
                thinking_pref = "off"
            cmd = [
                pi_info["node_exe"],
                pi_info["cli_path"],
                "-p",
                "--mode",
                "json",
                "--offline",
                "--provider",
                synced["provider"],
                "--model",
                synced["model"],
                "--thinking",
                thinking_pref,
            ]
            use_win_ps = sys.platform == "win32" and not _has_windows_git_bash()
            if use_win_ps:
                cmd += ["--extension", str(_ensure_win_shell_extension())]
            if session_id:
                sess_dir = Path.home() / ".mydive" / "history" / "sessions" / session_id
                sess_dir.mkdir(parents=True, exist_ok=True)
                cmd += ["--session-dir", str(sess_dir)]
            else:
                cmd.append("--no-session")
            for sk in list_skills(share_external=bool(s.get("share_external_skills", True)))[:12]:
                cmd += ["--skill", sk["dir"]]
            extra_sys = f"Working directory: {ws}. Reply concisely in Chinese after completing file edits."
            if use_win_ps:
                extra_sys += " Running on Windows without Git Bash: the bash tool executes PowerShell commands and bundled `python` is available on PATH."
            if mem:
                extra_sys += f"\n\n[User Memory]\n{mem[:2000]}"
            cmd += ["--append-system-prompt", extra_sys, prompt]
            if on_step:
                on_step(f"启动内置 Pi SDK v{pi_info['version'] or 'embedded'}（{synced['model']}）")
            summary, failed, rc = _run_subprocess_stream(
                cmd,
                cwd=ws,
                env=env,
                parser=_extract_pi_event_text,
                on_step=on_step,
                on_event=_on_pi_event,
                cancel_event=cancel_event,
            )
            post = (
                _open_post_run_result(prompt, ws, before_snap, run_started, touched_paths, summary, s, on_step)
                if not failed
                else {"workspace": str(ws), "opened_ide": "", "opened_app": "", "opened_target": "", "artifacts": []}
            )
            return {
                "ok": not failed,
                "runner": "pi",
                "embedded": True,
                "model": synced["model"],
                "workspace": post["workspace"],
                "opened_ide": post["opened_ide"],
                "opened_app": post["opened_app"],
                "opened_target": post["opened_target"],
                "artifacts": post["artifacts"],
                "summary": summary,
                "exit_code": rc,
            }

    # 2. External Claude Code CLI
    if chosen == "claude":
        cpath = ext["runners"]["claude"]["path"]
        if not cpath:
            return {
                "ok": False,
                "runner": "claude",
                "workspace": str(ws),
                "summary": "未检测到本机 Claude Code CLI（`claude`），请在「扩展与能力」切换回内置 Pi SDK 或安装 Claude Code。",
            }
        cmd = [cpath, "-p", "--output-format", "stream-json", "--verbose", prompt]
        if on_step:
            on_step("启动外部 Claude Code CLI")

        def _parse_claude(ev: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
            if ev.get("type") == "result":
                is_err = bool(ev.get("is_error"))
                res_txt = str(ev.get("result") or "")
                return (None, None if is_err else res_txt, res_txt if is_err else None)
            if ev.get("type") == "assistant":
                msg = ev.get("message") or {}
                for blk in msg.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        return (f"Claude Code 调用 {blk.get('name')}", None, None)
            return (None, None, None)

        summary, failed, rc = _run_subprocess_stream(
            cmd,
            cwd=ws,
            env=env,
            parser=_parse_claude,
            on_step=on_step,
            on_event=_on_claude_event,
            cancel_event=cancel_event,
        )
        post = (
            _open_post_run_result(prompt, ws, before_snap, run_started, touched_paths, summary, s, on_step)
            if not failed
            else {"workspace": str(ws), "opened_ide": "", "opened_app": "", "opened_target": "", "artifacts": []}
        )
        return {
            "ok": not failed,
            "runner": "claude",
            "workspace": post["workspace"],
            "opened_ide": post["opened_ide"],
            "opened_app": post["opened_app"],
            "opened_target": post["opened_target"],
            "artifacts": post["artifacts"],
            "summary": summary,
            "exit_code": rc,
        }

    # 3. External Codex CLI
    if chosen == "codex":
        xpath = ext["runners"]["codex"]["path"]
        if not xpath:
            return {
                "ok": False,
                "runner": "codex",
                "workspace": str(ws),
                "summary": "未检测到本机 Codex CLI（`codex`），请在「扩展与能力」切换回内置 Pi SDK 或安装 Codex CLI。",
            }
        cmd = [xpath, "exec", "--json", prompt]
        if on_step:
            on_step("启动外部 Codex CLI")

        def _parse_codex(ev: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
            if ev.get("type") == "error":
                return (None, None, str(ev.get("message") or "Codex 返回错误"))
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                return (None, str(item["text"]), None)
            if item.get("type") == "command_execution" and item.get("command"):
                return (f"Codex 执行：{str(item['command'])[:70]}", None, None)
            return (None, None, None)

        summary, failed, rc = _run_subprocess_stream(
            cmd, cwd=ws, env=env, parser=_parse_codex, on_step=on_step, cancel_event=cancel_event
        )
        post = (
            _open_post_run_result(prompt, ws, before_snap, run_started, touched_paths, summary, s, on_step)
            if not failed
            else {"workspace": str(ws), "opened_ide": "", "opened_app": "", "opened_target": "", "artifacts": []}
        )
        return {
            "ok": not failed,
            "runner": "codex",
            "workspace": post["workspace"],
            "opened_ide": post["opened_ide"],
            "opened_app": post["opened_app"],
            "opened_target": post["opened_target"],
            "artifacts": post["artifacts"],
            "summary": summary,
            "exit_code": rc,
        }

    # 4. Built-in fallback (always available even without Node/CLI)
    opened_ide = open_in_ide(ws, s) if not is_document_task(prompt) else None
    return {
        "ok": True,
        "runner": "builtin",
        "workspace": str(ws),
        "opened_ide": opened_ide or "",
        "opened_app": opened_ide or "",
        "artifacts": [],
        "summary": f"已准备好项目目录 {ws}" + (f" 并在 {opened_ide.upper()} 打开" if opened_ide else "") + "。",
    }


def _run_local_pixel_op(src_path: Path, prompt: str, out_dir: Path) -> dict[str, Any]:
    """Fast local image transform via Pillow (or macOS `sips`), <0.2s."""
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    ext = src_path.suffix.lower() or ".png"
    target_ext = ext
    # Strip attached `[本地参考路径]` block so source filename `.png` never overrides `"转成 jpg"`
    clean_prompt = re.split(r"\[本地参考路径\]", prompt or "", maxsplit=1)[0]
    m_conv = re.search(r"(?:转成|转换为|导出为|保存为|convert\s+to)\s*\.?(png|jpe?g|webp|bmp|gif)\b", clean_prompt, re.I)
    if m_conv:
        fmt = m_conv.group(1).lower()
        target_ext = ".jpg" if fmt in ("jpg", "jpeg") else f".{fmt}"
    elif re.search(r"\b(?:jpg|jpeg)\b", clean_prompt, re.I):
        target_ext = ".jpg"
    elif re.search(r"\bwebp\b", clean_prompt, re.I):
        target_ext = ".webp"
    elif re.search(r"\bpng\b", clean_prompt, re.I):
        target_ext = ".png"

    with Image.open(src_path) as im:
        w, h = im.size
        ops: list[str] = []
        m_dim = re.search(r"(\d{2,5})\s*[xX×*]\s*(\d{2,5})", prompt)
        if m_dim:
            nw, nh = max(16, int(m_dim.group(1))), max(16, int(m_dim.group(2)))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            ops.append(f"缩放至 {nw}x{nh}")
        elif re.search(r"(?:缩小一半|50%|一半大小)", prompt):
            im = im.resize((max(16, w // 2), max(16, h // 2)), Image.Resampling.LANCZOS)
            ops.append(f"缩小至 {w // 2}x{h // 2}")
        if re.search(r"(?:灰度|黑白|grayscale)", prompt, re.I):
            im = im.convert("L")
            ops.append("转为灰度")
        m_rot = re.search(r"旋转\s*(-?\d+)", prompt)
        if m_rot:
            deg = int(m_rot.group(1))
            im = im.rotate(-deg, expand=True)
            ops.append(f"旋转 {deg}°")

        quality = 80 if re.search(r"(?:压缩|compress)", prompt, re.I) else 92
        if target_ext in (".jpg", ".jpeg") and im.mode in ("RGBA", "P"):
            im = im.convert("RGB")
        out_path = out_dir / f"{src_path.stem}_edited{target_ext}"
        save_kwargs: dict[str, Any] = {}
        if target_ext in (".jpg", ".jpeg", ".webp"):
            save_kwargs["quality"] = quality
            ops.append(f"画质 {quality}")
        im.save(out_path, **save_kwargs)
        fw, fh = im.size
    return {
        "ok": True,
        "engine": "pillow",
        "output_path": str(out_path),
        "artifacts": [str(out_path)],
        "summary": f"已完成本地图片处理（{'，'.join(ops) or '格式转换'}，输出 {fw}x{fh}）：{out_path}",
    }


def _call_ai_image_api(prompt: str, settings: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    """Call OpenAI-compatible Images API or Gemini Image model reusing providers from 模型与规划."""
    import httpx
    from .channels import load_channels
    from .desktop_api import BUILTIN_PROVIDERS
    from .subscriptions import load_accounts

    s = {**EXTENSION_DEFAULTS, **(settings or {})}
    api_keys = dict(s.get("api_keys") or {})
    raw_prov = str(s.get("image_api_provider") or "").strip()
    model = str(s.get("image_api_model") or "").strip()
    if not raw_prov or raw_prov.lower() == "auto":
        raw_prov = str(s.get("provider") or "").strip()

    proto = "openai"
    base = str(s.get("image_api_base_url") or "").strip().rstrip("/")
    key = str(api_keys.get("IMAGE_API_KEY") or "").strip()

    if raw_prov.startswith("channel:"):
        cid = raw_prov[len("channel:") :]
        ch = next((c for c in load_channels() if c.id == cid), None)
        if ch is not None:
            base = ch.base_url.rstrip("/")
            key = key or str(ch.api_key or "").strip()
            proto = "gemini" if ch.protocol == "google" else "openai"
            if not model:
                model = (ch.selected_models or ch.fetched_models or [""])[0]
    elif raw_prov.startswith("sub:"):
        aid = raw_prov[len("sub:") :]
        acc = next((a for a in load_accounts() if a.id == aid), None)
        if acc is not None:
            base = acc.base_url.rstrip("/")
            key = key or str(acc.access_token or "").strip()
            proto = "gemini" if acc.protocol == "google" else "openai"
            if not model:
                model = (acc.selected_models or acc.fetched_models or [""])[0]
    elif raw_prov.lower() == "gemini":
        proto = "gemini"
        key = key or str(api_keys.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
    else:
        bp = next((p for p in BUILTIN_PROVIDERS if p["id"].lower() == raw_prov.lower()), None)
        if bp is not None and bp.get("key_env"):
            ke = str(bp["key_env"])
            key = key or str(api_keys.get(ke) or os.environ.get(ke) or "").strip()
        if not key:
            key = str(api_keys.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        if not key and (api_keys.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")):
            proto = "gemini"
            key = str(api_keys.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()

    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"mydive_image_{time.strftime('%Y%m%d_%H%M%S')}.png"

    if proto == "gemini":
        if not key:
            return {"ok": False, "engine": "gemini-image", "summary": "未配置 Gemini API Key，请在「模型与规划」中配置 Gemini 或自定义渠道。"}
        mdl = model or "gemini-2.5-flash-image"
        api_base = base or "https://generativelanguage.googleapis.com/v1beta"
        url = f"{api_base}/models/{mdl}:generateContent?key={key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
        }
        resp = httpx.post(url, json=payload, timeout=90.0, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
        for cand in data.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    out_file.write_bytes(base64.b64decode(inline["data"]))
                    return {
                        "ok": True,
                        "engine": f"gemini:{mdl}",
                        "output_path": str(out_file),
                        "artifacts": [str(out_file)],
                        "summary": f"已用 {mdl} 生成图片并保存到：{out_file}",
                    }
        return {"ok": False, "engine": f"gemini:{mdl}", "summary": "Gemini 未返回图像数据，请确认所选模型支持图像输出。"}

    if not base:
        base = "https://api.openai.com/v1"
    if not key:
        return {"ok": False, "engine": "openai-image", "summary": "未配置可用生图渠道密钥，请在「模型与规划」中配置 OpenAI / Gemini 或自定义渠道。"}
    mdl = model or "gpt-image-1"
    endpoint = base if base.endswith("/images/generations") else f"{base}/images/generations"
    resp = httpx.post(
        endpoint,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"model": mdl, "prompt": prompt, "size": "1024x1024"},
        timeout=90.0,
        follow_redirects=True,
    )
    resp.raise_for_status()
    data = resp.json()
    first = (data.get("data") or [{}])[0]
    if first.get("b64_json"):
        out_file.write_bytes(base64.b64decode(first["b64_json"]))
    elif first.get("url"):
        img_resp = httpx.get(first["url"], timeout=60.0, follow_redirects=True)
        img_resp.raise_for_status()
        out_file.write_bytes(img_resp.content)
    else:
        return {"ok": False, "engine": f"image:{mdl}", "summary": "上游生图接口未返回图像内容。"}
    return {
        "ok": True,
        "engine": f"image:{mdl}",
        "output_path": str(out_file),
        "artifacts": [str(out_file)],
        "summary": f"已用 {mdl} 生成图片并保存到：{out_file}",
    }


def run_image_task(
    prompt: str,
    settings: dict[str, Any],
    *,
    input_paths: list[str] | None = None,
    mode: str = "",
    output_dir: str = "",
    on_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Smart Image & Photoshop Router (Pixel ops -> Pillow, Pro/PSD -> Photoshop, Gen/Edit -> AI Image API)."""
    s = {**EXTENSION_DEFAULTS, **(settings or {})}
    route_mode = (mode or str(s.get("image_route_mode") or "smart")).strip().lower()
    refs = list(input_paths or []) + extract_paths_from_prompt(prompt)
    img_files = [Path(p) for p in refs if Path(p).is_file() and Path(p).suffix.lower() in _IMG_EXTS]
    first_img = img_files[0] if img_files else None
    out_dir = Path(output_dir).expanduser() if output_dir.strip() else (first_img.parent if first_img else Path.home() / "Desktop")

    # 1. Explicit Photoshop or `.psd` file
    wants_ps = route_mode == "photoshop" or bool(_PS_EXPLICIT_RE.search(prompt)) or (first_img is not None and first_img.suffix.lower() == ".psd")
    if wants_ps:
        ps = detect_photoshop()
        if not ps["installed"]:
            return {
                "ok": False,
                "engine": "photoshop",
                "summary": "未检测到本机 Adobe Photoshop，建议在「扩展与能力」将图片路由切换为「AI 生图模型」或「智能分流」。",
            }
        if on_step:
            on_step(f"调用本机 {ps['name']}")
        if sys.platform == "darwin":
            cmd = ["open", "-a", ps["path"]] + ([str(first_img)] if first_img else [])
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            cmd = [ps["path"]] + ([str(first_img)] if first_img else [])
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {
            "ok": True,
            "engine": "photoshop",
            "summary": f"已在 {ps['name']} 中打开" + (f" {first_img.name}" if first_img else "") + "。",
        }

    # 2. Fast deterministic local pixel operation when an image is provided
    auto_open = bool(s.get("coding_auto_open_ide", True)) and str(s.get("coding_ide") or "auto").strip().lower() != "none"
    if first_img is not None and _PIXEL_OP_RE.search(prompt) and route_mode != "ai_model":
        if on_step:
            on_step(f"本机 Pillow 快速处理 {first_img.name}")
        res = _run_local_pixel_op(first_img, prompt, out_dir)
        if res.get("ok") and res.get("output_path") and auto_open:
            out_p = Path(res["output_path"])
            if open_with_default_app(out_p):
                res["opened_app"] = "default"
                if on_step:
                    on_step(f"已用系统默认图片软件打开：{out_p.name}")
        return res

    # 3. Built-in AI Image Generation / Editing API
    if on_step:
        on_step("调用内置 AI 生图引擎生成图像")
    res = _call_ai_image_api(prompt, s, out_dir)
    if res.get("ok") and res.get("output_path") and auto_open:
        out_p = Path(res["output_path"])
        if open_with_default_app(out_p):
            res["opened_app"] = "default"
            if on_step:
                on_step(f"已用系统默认图片软件打开：{out_p.name}")
    return res
