"""Headless concurrent tools (web_fetch, clipboard, open_url, run_cmd, browser CDP).

Executed in parallel via asyncio.gather without locking the physical mouse or
waiting on screenshot loops, inspired by Skydive's multi-lane execution model.
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import subprocess
import sys
import urllib.request
from typing import Any

from . import browser_cdp as cdp

_DANGEROUS_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo|rm\s+-rf|mkfs|dd\s+if=|shutdown|reboot|halt|format\s+[a-z]:|del\s+/[fsq]|rd\s+/s|diskutil\s+erase)",
    re.I,
)
_SCRIPT_STYLE = re.compile(r"<(?:script|style|noscript|svg)[^>]*>.*?</(?:script|style|noscript|svg)>", re.S | re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"[ \t]{2,}")
_BLANKS = re.compile(r"\n{3,}")


def _fetch_sync(url: str, max_chars: int = 3500, timeout: float = 10.0) -> dict[str, Any]:
    target = url.strip()
    if not target:
        return {"ok": False, "error": "empty url"}
    if "://" not in target:
        target = "https://" + target
    req = urllib.request.Request(
        target,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/134.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8",
        },
    )
    import urllib.error

    status_code = 200
    resp_headers: dict[str, str] = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            resp_headers = dict(resp.headers.items())
            raw = resp.read(512 * 1024).decode("utf-8", errors="ignore")
            final_url = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code or 0)
        resp_headers = dict(exc.headers.items()) if exc.headers else {}
        raw = exc.read(64 * 1024).decode("utf-8", errors="ignore") if exc.fp else ""
        final_url = exc.geturl() or target
        challenge = cdp.detect_human_verification(
            url=final_url,
            html_snippet=raw,
            status_code=status_code,
            headers=resp_headers,
        )
        if challenge:
            return {
                "ok": False,
                "url": final_url,
                "needs_human_action": True,
                "human_verification": challenge,
                "error": f"检测到 {challenge['provider']} 人机验证拦截（HTTP {status_code}），已停止自动请求，请在浏览器中手动完成验证。",
            }
        raise
    title = ""
    if "html" in ctype.lower() or "<html" in raw[:400].lower():
        m = _TITLE.search(raw)
        if m:
            title = html.unescape(_TAGS.sub("", m.group(1))).strip()[:160]
        cleaned = _SCRIPT_STYLE.sub(" ", raw)
        cleaned = _TAGS.sub("\n", cleaned)
        text = html.unescape(cleaned)
    else:
        text = raw
    text = _SPACES.sub(" ", text)
    text = _BLANKS.sub("\n\n", text).strip()
    challenge = cdp.detect_human_verification(
        title=title,
        url=final_url,
        text=text,
        html_snippet=raw,
        status_code=status_code,
        headers=resp_headers,
    )
    if challenge:
        return {
            "ok": False,
            "url": final_url,
            "title": title,
            "needs_human_action": True,
            "human_verification": challenge,
            "error": f"检测到 {challenge['provider']} 人机验证页，已停止自动抓取，请在可见浏览器中手动完成验证。",
        }
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return {"ok": True, "url": final_url, "title": title, "text": text}


async def web_fetch(url: str, max_chars: int = 3500) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_fetch_sync, url, max_chars)
    except Exception as exc:
        return {"ok": False, "url": url, "error": str(exc)[:200]}


def _clipboard_sync(action: str, text: str = "") -> dict[str, Any]:
    act = (action or "read").strip().lower()
    if sys.platform == "darwin":
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString

            pb = NSPasteboard.generalPasteboard()
            if act == "write":
                pb.clearContents()
                pb.setString_forType_(text, NSPasteboardTypeString)
                return {"ok": True, "written": len(text)}
            val = pb.stringForType_(NSPasteboardTypeString)
            return {"ok": True, "text": str(val or "")[:4000]}
        except Exception:
            env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
            if act == "write":
                subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), env=env, timeout=2.0, check=True)
                return {"ok": True, "written": len(text)}
            r = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, env=env, timeout=2.0, check=True)
            return {"ok": True, "text": r.stdout.decode("utf-8", errors="ignore")[:4000]}
    if sys.platform == "win32":
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        if act == "write":
            subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                           input=text.encode("utf-8"), timeout=3.0, check=True, **kw)
            return {"ok": True, "written": len(text)}
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                           capture_output=True, timeout=3.0, check=True, **kw)
        return {"ok": True, "text": r.stdout.decode("utf-8", errors="ignore")[:4000]}
    return {"ok": False, "error": "unsupported platform"}


async def clipboard_op(action: str = "read", text: str = "") -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_clipboard_sync, action, text)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}


def _open_one_sync(target: str, background: bool = False) -> dict[str, Any]:
    t = target.strip()
    if not t:
        return {"ok": False, "error": "empty target"}
    if sys.platform == "darwin":
        cmd = ["/usr/bin/open", *(["-g"] if background else []), t]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if r.returncode != 0 and not t.startswith(("http://", "https://")):
            r = subprocess.run(["/usr/bin/open", *(["-g"] if background else []), "-a", t], capture_output=True, text=True, timeout=5)
        return {"ok": r.returncode == 0, "target": t, **({"error": r.stderr.strip()[:160]} if r.returncode != 0 else {})}
    if sys.platform == "win32":
        if background:
            import ctypes

            ctypes.windll.shell32.ShellExecuteW(None, "open", t, None, None, 4)
        else:
            os.startfile(t)  # type: ignore[attr-defined]
        return {"ok": True, "target": t}
    return {"ok": False, "target": t, "error": "unsupported platform"}


async def open_urls(targets: list[str], *, background: bool = False) -> dict[str, Any]:
    clean = [str(x).strip() for x in (targets or []) if str(x).strip()][:8]
    if not clean:
        return {"ok": False, "error": "no targets"}
    results = await asyncio.gather(*(asyncio.to_thread(_open_one_sync, t, background) for t in clean))
    return {"ok": all(r.get("ok") for r in results), "results": results}


async def run_cmd(command: str, *, timeout: float = 15.0) -> dict[str, Any]:
    cmd = (command or "").strip()
    if not cmd:
        return {"ok": False, "error": "empty command"}
    if _DANGEROUS_CMD.search(cmd):
        return {"ok": False, "error": "高危破坏性命令已被安全拦截，请由用户手动确认执行"}
    kw: dict[str, Any] = {"stdout": asyncio.subprocess.PIPE, "stderr": asyncio.subprocess.PIPE}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = await asyncio.create_subprocess_shell(cmd, **kw)
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, min(30.0, float(timeout))))
    except TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return {"ok": False, "error": f"命令超时（>{timeout}s）"}
    stdout = out_b.decode("utf-8", errors="ignore").strip()[:3000]
    stderr = err_b.decode("utf-8", errors="ignore").strip()[:1000]
    return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": stdout, "stderr": stderr}


async def run_browser_op(args: dict[str, Any]) -> dict[str, Any]:
    try:
        return await cdp.browser_dispatch(args)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240]}


async def run_headless_op(op: dict[str, Any], *, background: bool = False) -> dict[str, Any]:
    kind = str(op.get("kind") or op.get("tool") or "").strip().lower()
    if kind == "web_fetch":
        return await web_fetch(str(op.get("url") or ""), int(op.get("max_chars") or 3500))
    if kind == "open_url":
        raw = op.get("urls") if isinstance(op.get("urls"), list) else [op.get("url") or op.get("target") or ""]
        return await open_urls([str(x) for x in raw], background=background)
    if kind == "clipboard":
        return await clipboard_op(str(op.get("action") or "read"), str(op.get("text") or ""))
    if kind == "run_cmd":
        return await run_cmd(str(op.get("command") or op.get("cmd") or ""), timeout=float(op.get("timeout") or 15.0))
    if kind == "browser":
        return await run_browser_op(op)
    return {"ok": False, "error": f"unknown headless op: {kind}"}


async def run_parallel_ops(ops: list[dict[str, Any]], *, background: bool = False) -> list[dict[str, Any]]:
    batch = [op for op in (ops or []) if isinstance(op, dict)][:6]
    if not batch:
        return []
    raw = await asyncio.gather(*(run_headless_op(op, background=background) for op in batch), return_exceptions=True)
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Exception):
            out.append({"ok": False, "error": str(item)[:200]})
        else:
            out.append(item)
    return out
