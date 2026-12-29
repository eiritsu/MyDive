"""Lightweight multi-browser direct control lane (zero extra dependencies).

Supports:
- Chromium (Chrome / Edge / Brave / Arc) on macOS & Windows via CDP (`9222`)
- Firefox on macOS & Windows via built-in WebDriver BiDi (`9229`, over `websockets`)
- Safari on macOS via native AppleScript (`osascript` + `do JavaScript`)

All operations run without moving the physical cursor or waiting on screenshot loops.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CDP_PORTS = (9222, 9223, 9333)
DEFAULT_FIREFOX_PORT = 9229
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ws_connect_kwargs() -> dict[str, Any]:
    """Return kwargs for websockets.connect bypassing system proxies for loopback CDP/BiDi."""
    import inspect
    import websockets

    kw: dict[str, Any] = {"max_size": 4 * 1024 * 1024, "open_timeout": 3.0}
    try:
        if "proxy" in inspect.signature(websockets.connect).parameters:
            kw["proxy"] = None
    except Exception:
        pass
    return kw


def _cdp_ports(preferred: int | None = None) -> list[int]:
    out: list[int] = []
    for p in (preferred, os.environ.get("MYDIVE_CDP_PORT"), *DEFAULT_CDP_PORTS):
        try:
            n = int(p)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if 1024 <= n <= 65535 and n not in out:
            out.append(n)
    return out or [9222]


def _http_json(port: int, path: str, *, method: str = "GET", timeout: float = 1.2) -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="ignore").strip()
    return json.loads(raw) if raw else {}


def _cdp_info_matches_browser(info: dict[str, Any], browser: str) -> bool:
    b = (browser or "").strip().lower()
    if b not in ("chrome", "edge", "brave"):
        return True
    prod = str(info.get("Browser") or "").lower()
    if b == "edge":
        return "edg/" in prod or "edge" in prod
    if b == "chrome":
        return "chrome/" in prod and "edg/" not in prod and "brave" not in prod
    if b == "brave":
        return "brave" in prod
    return True


def discover_cdp_port(preferred: int | None = None, *, browser: str = "") -> tuple[int | None, dict[str, Any]]:
    for port in _cdp_ports(preferred):
        try:
            info = _http_json(port, "/json/version", timeout=0.4)
            if isinstance(info, dict) and info.get("webSocketDebuggerUrl") and _cdp_info_matches_browser(info, browser):
                return port, info
        except Exception:
            continue
    return None, {}


def _pick_free_cdp_port(preferred: int | None = None, *, browser: str = "") -> int:
    b = (browser or "").strip().lower()
    order: list[Any]
    if b == "edge":
        order = [preferred, 9223, 9222, 9333]
    elif b == "chrome":
        order = [preferred, 9222, 9223, 9333]
    else:
        order = [preferred, *DEFAULT_CDP_PORTS]
    candidates: list[int] = []
    for p in order:
        try:
            n = int(p)
        except (TypeError, ValueError):
            continue
        if 1024 <= n <= 65535 and n not in candidates:
            candidates.append(n)
    for p in candidates:
        existing, _ = discover_cdp_port(p)
        if existing is None and not _tcp_open(p):
            return p
    return candidates[0] if candidates else 9222


def _find_chromium_binary(prefer: str = "") -> str | None:
    pref = prefer.lower()
    if sys.platform == "darwin":
        candidates = [
            ("chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("brave", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            ("arc", "/Applications/Arc.app/Contents/MacOS/Arc"),
            ("chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        if pref:
            candidates.sort(key=lambda kv: 0 if pref in kv[0] else 1)
        for _, c in candidates:
            if os.path.isfile(c):
                return c
    elif sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rels = [
            ("chrome", r"Google\Chrome\Application\chrome.exe"),
            ("edge", r"Microsoft\Edge\Application\msedge.exe"),
            ("brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        ]
        if pref:
            rels.sort(key=lambda kv: 0 if pref in kv[0] else 1)
        for _, rel in rels:
            for r in roots:
                if not r:
                    continue
                p = os.path.join(r, rel)
                if os.path.isfile(p):
                    return p
    for name in ("google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _find_firefox_binary() -> str | None:
    if sys.platform == "darwin":
        for c in (
            "/Applications/Firefox.app/Contents/MacOS/firefox",
            "/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox",
            "/Applications/Firefox Nightly.app/Contents/MacOS/firefox",
        ):
            if os.path.isfile(c):
                return c
    elif sys.platform == "win32":
        for r in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not r:
                continue
            for rel in (r"Mozilla Firefox\firefox.exe", r"Firefox Developer Edition\firefox.exe"):
                p = os.path.join(r, rel)
                if os.path.isfile(p):
                    return p
    return shutil.which("firefox")


def _spawn_detached(cmd: list[str]) -> None:
    kw: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    else:
        kw["start_new_session"] = True
    subprocess.Popen(cmd, **kw)


# Shared DOM extraction & action JS snippets used across CDP, Firefox BiDi & Safari.
_READ_JS = r"""(() => {
  const txt = (document.body?.innerText || "").replace(/\n{3,}/g, "\n\n").trim();
  const els = [];
  const seen = new Set();
  const nodes = document.querySelectorAll("a[href],button,input,textarea,select,[role=button],[role=link],[role=textbox],[contenteditable=true]");
  for (const el of nodes) {
    if (els.length >= 45) break;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.bottom < 0 || r.top > window.innerHeight * 2) continue;
    const st = getComputedStyle(el);
    if (st.visibility === "hidden" || st.display === "none") continue;
    const tag = el.tagName.toLowerCase();
    const label = (el.innerText || el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.getAttribute("title") || el.value || "").trim().replace(/\s+/g, " ").slice(0, 60);
    if (!label && tag !== "input" && tag !== "textarea") continue;
    let sel = "";
    if (el.id) sel = "#" + CSS.escape(el.id);
    else if (el.getAttribute("name")) sel = `${tag}[name="${el.getAttribute("name").replace(/"/g, '\\"')}"]`;
    else if (el.getAttribute("aria-label")) sel = `${tag}[aria-label="${el.getAttribute("aria-label").replace(/"/g, '\\"')}"]`;
    else if (el.getAttribute("placeholder")) sel = `${tag}[placeholder="${el.getAttribute("placeholder").replace(/"/g, '\\"')}"]`;
    else {
      const idx = els.length;
      el.setAttribute("data-mydive-id", String(idx));
      sel = `[data-mydive-id="${idx}"]`;
    }
    if (seen.has(sel)) continue;
    seen.add(sel);
    const item = { tag, label, selector: sel };
    if (tag === "a" && el.href) item.href = el.href.slice(0, 140);
    if (tag === "input" || tag === "textarea") item.type = el.type || tag;
    els.push(item);
  }
  let challengeWidget = "";
  if (document.querySelector('.cf-turnstile, iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile.cloudflare.com"], input[name="cf-turnstile-response"]')) {
    challengeWidget = "Cloudflare Turnstile";
  } else if (document.querySelector('.g-recaptcha, iframe[src*="google.com/recaptcha"], iframe[src*="recaptcha.net"]')) {
    challengeWidget = "reCAPTCHA";
  } else if (document.querySelector('.h-captcha, iframe[src*="hcaptcha.com"]')) {
    challengeWidget = "hCaptcha";
  } else if (document.querySelector('.geetest_holder, .geetest_captcha, iframe[src*="geetest"]')) {
    challengeWidget = "Geetest";
  }
  return JSON.stringify({ url: location.href, title: document.title, text: txt, elements: els, challenge_widget: challengeWidget });
})()"""


_CF_TITLE_RE = re.compile(
    r"(?:^just a moment\.{0,3}$|^attention required!\s*\|\s*cloudflare|^checking your browser|^请稍候[.。…]*$|^one more step$|^ddos-guard$|^security check$|^human verification$)",
    re.I,
)
_CHALLENGE_URL_RE = re.compile(
    r"(?:/cdn-cgi/challenge-platform|challenges\.cloudflare\.com|__cf_chl_|turnstile\.cloudflare\.com|google\.com/recaptcha|hcaptcha\.com|captcha\.geetest)",
    re.I,
)
_CF_BODY_RE = re.compile(
    r"(?:verify you are human|checking if the site connection is secure|performing security verification|enable javascript and cookies to continue|确认您是真人|验证您是真人|请完成以下操作.{0,12}真人|ray id:\s*[0-9a-f]{8,})",
    re.I,
)
_GENERIC_CAPTCHA_BODY_RE = re.compile(
    r"(?:verify that you are not a robot|i'?m not a robot|请完成安全验证|请拖动滑块完成拼图|人机身份验证|安全验证中|行为验证|access denied.{0,80}reference\s*#)",
    re.I | re.S,
)


def detect_human_verification(
    *,
    title: str = "",
    url: str = "",
    text: str = "",
    html_snippet: str = "",
    challenge_widget: str = "",
    status_code: int = 0,
    headers: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """Read-only detector for Cloudflare / CAPTCHA / anti-bot interstitial pages.

    Returns a descriptor dict when human intervention is required so the agent can
    pause immediately and hand off to the user in a visible browser window.
    """
    t = (title or "").strip()
    u = (url or "").strip()
    body = (text or "").strip()
    raw = (html_snippet or "")[:12000]
    widget = (challenge_widget or "").strip()
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

    if hdrs.get("cf-mitigated", "").lower() == "challenge":
        return {
            "provider": "Cloudflare",
            "reason": "检测到 Cloudflare 安全验证响应（cf-mitigated: challenge）",
            "url": u,
            "title": t,
        }
    if widget:
        prov = "Cloudflare" if "cloudflare" in widget.lower() else widget
        return {
            "provider": prov,
            "reason": f"页面包含 {widget} 人机验证组件",
            "url": u,
            "title": t,
        }
    if u and _CHALLENGE_URL_RE.search(u):
        prov = "Cloudflare" if ("cf_" in u.lower() or "cloudflare" in u.lower() or "cdn-cgi" in u.lower()) else "人机验证"
        return {
            "provider": prov,
            "reason": f"当前页面已跳转至 {prov} 安全验证页",
            "url": u,
            "title": t,
        }
    if t and _CF_TITLE_RE.search(t):
        prov = "Cloudflare" if ("cloudflare" in t.lower() or "just a moment" in t.lower() or "请稍候" in t) else "人机验证"
        return {
            "provider": prov,
            "reason": f"页面标题显示正在进行安全检查（{t[:60]}）",
            "url": u,
            "title": t,
        }
    # For body/HTML text markers, require short interstitial or 403/503 status to avoid false positives on articles.
    short_page = len(body) < 2500 or status_code in (403, 429, 503)
    combined = f"{body[:2500]}\n{raw}"
    if short_page and _CF_BODY_RE.search(combined):
        return {
            "provider": "Cloudflare",
            "reason": "检测到 Cloudflare 真人验证提示",
            "url": u,
            "title": t,
        }
    if short_page and _GENERIC_CAPTCHA_BODY_RE.search(combined):
        return {
            "provider": "人机验证",
            "reason": "检测到站点安全验证 / 验证码拦截页",
            "url": u,
            "title": t,
        }
    return None


def _click_js(selector: str, text: str) -> str:
    return f"""(() => {{
      const sel = {json.dumps(selector.strip())}, txt = {json.dumps(text.strip().lower())};
      let el = sel ? document.querySelector(sel) : null;
      if (!el && txt) {{
        const nodes = document.querySelectorAll("a,button,[role=button],[role=link],input[type=submit],label,span,div");
        for (const n of nodes) {{
          const t = (n.innerText || n.getAttribute("aria-label") || n.value || "").trim().toLowerCase();
          if (t && (t === txt || t.includes(txt))) {{
            const r = n.getBoundingClientRect();
            if (r.width >= 4 && r.height >= 4) {{ el = n; break; }}
          }}
        }}
      }}
      if (!el) return JSON.stringify({{ok: false, error: "未找到匹配元素"}});
      el.scrollIntoView({{block: "center", behavior: "instant"}});
      el.click();
      return JSON.stringify({{ok: true, tag: el.tagName.toLowerCase(), label: (el.innerText || el.getAttribute("aria-label") || "").trim().slice(0, 80)}});
    }})()"""


def _fill_js(selector: str, value: str, submit: bool) -> str:
    return f"""(() => {{
      const sel = {json.dumps(selector.strip())}, val = {json.dumps(value)}, sub = {json.dumps(bool(submit))};
      let el = sel ? document.querySelector(sel) : document.querySelector("input:not([type=hidden]),textarea,[contenteditable=true]");
      if (!el) return JSON.stringify({{ok: false, error: "未找到输入框"}});
      el.focus();
      if (el.isContentEditable) {{
        el.textContent = val;
      }} else {{
        const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(el, val);
        else el.value = val;
      }}
      el.dispatchEvent(new Event("input", {{bubbles: true}}));
      el.dispatchEvent(new Event("change", {{bubbles: true}}));
      if (sub) {{
        el.dispatchEvent(new KeyboardEvent("keydown", {{key: "Enter", code: "Enter", keyCode: 13, bubbles: true}}));
        el.dispatchEvent(new KeyboardEvent("keyup", {{key: "Enter", code: "Enter", keyCode: 13, bubbles: true}}));
        if (el.form && typeof el.form.requestSubmit === "function") el.form.requestSubmit();
        else if (el.form) el.form.submit();
      }}
      return JSON.stringify({{ok: true, tag: el.tagName.toLowerCase(), submitted: sub}});
    }})()"""


def _norm_url(url: str) -> str:
    u = (url or "").strip() or "about:blank"
    if "://" not in u and u != "about:blank":
        u = "https://" + u
    return u


# ------------------------------------------------------------------ Chromium CDP

def _chromium_slug(exe: str) -> str:
    base = os.path.basename(exe or "").lower()
    if "msedge" in base or "edge" in base:
        return "edge"
    if "chrome" in base:
        return "chrome"
    if "brave" in base:
        return "brave"
    return "chromium"


def _browser_profile_dir(exe: str, transport: str) -> Path:
    slug = _chromium_slug(exe)
    profile = Path.home() / ".config" / "mydive" / f"cdp-{transport}-{slug}"
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def launch_cdp_browser(port: int | None = None, *, url: str = "about:blank", prefer: str = "") -> dict[str, Any]:
    existing, info = discover_cdp_port(port, browser=prefer)
    if existing:
        return {"ok": True, "browser_kind": "chromium", "port": existing, "browser": info.get("Browser", ""), "launched": False}
    exe = _find_chromium_binary(prefer)
    if not exe:
        return {"ok": False, "error": "未找到 Chrome / Edge / Brave 浏览器"}
    slug = _chromium_slug(exe)
    target_port = _pick_free_cdp_port(port, browser=prefer or slug)
    profile = _browser_profile_dir(exe, "port")
    _spawn_detached([
        exe,
        f"--remote-debugging-port={target_port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-fre",
        *(["--do-not-de-elevate", "--disable-background-mode", "--no-service-autorun"] if sys.platform == "win32" else []),
        _norm_url(url),
    ])
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        found, ver = discover_cdp_port(target_port, browser=prefer or slug)
        if found:
            return {"ok": True, "browser_kind": "chromium", "port": found, "browser": ver.get("Browser", ""), "launched": True}
        time.sleep(0.2)
    return {"ok": False, "error": f"已启动浏览器但 CDP 端口 {target_port} 未就绪"}


async def _cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
    import websockets

    async with asyncio.timeout(timeout):
        async with websockets.connect(ws_url, **_ws_connect_kwargs()) as ws:
            await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise RuntimeError(str(msg["error"].get("message") or msg["error"]))
                    return msg.get("result") or {}


def _list_tabs_sync(port: int) -> list[dict[str, Any]]:
    raw = _http_json(port, "/json/list", timeout=1.5)
    tabs: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if item.get("type") != "page":
            continue
        url = str(item.get("url") or "")
        if url.startswith(("devtools://", "chrome-extension://")):
            continue
        tabs.append({
            "id": str(item.get("id") or ""),
            "title": str(item.get("title") or "")[:120],
            "url": url[:300],
            "ws": str(item.get("webSocketDebuggerUrl") or ""),
        })
    return tabs


def _is_internal_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return (
        not u
        or u == "about:blank"
        or u.startswith(("chrome://", "edge://", "devtools://", "chrome-extension://", "brave://"))
    )


def _pick_tab(tabs: list[dict[str, Any]], tab_id: str | None = None) -> dict[str, Any]:
    if not tabs:
        raise RuntimeError("浏览器当前没有打开的页面标签")
    if tab_id:
        for t in tabs:
            if t["id"] == tab_id or t["id"].startswith(tab_id):
                return t
    for t in tabs:
        if not _is_internal_url(str(t.get("url") or "")):
            return t
    return tabs[0]


async def _wait_cdp_tab_ready(ws_url: str, fallback_url: str, fallback_title: str, *, max_wait: float = 4.5) -> tuple[str, str]:
    """Wait briefly until the newly opened/navigated tab finishes initial DOM load."""
    if not ws_url or fallback_url == "about:blank":
        return fallback_url, fallback_title
    deadline = time.monotonic() + max_wait
    cur_url, cur_title = fallback_url, fallback_title
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        try:
            st = await _cdp_call(
                ws_url,
                "Runtime.evaluate",
                {
                    "expression": (
                        "JSON.stringify({ready: document.readyState, url: location.href, "
                        "title: document.title, len: (document.body?.innerText || '').trim().length})"
                    ),
                    "returnByValue": True,
                },
                timeout=2.5,
            )
            val = json.loads((st.get("result") or {}).get("value") or "{}")
            cur_url = str(val.get("url") or cur_url)
            cur_title = str(val.get("title") or cur_title)
            ready = str(val.get("ready") or "")
            body_len = int(val.get("len") or 0)
            if (ready == "complete" and body_len >= 40) or (ready in ("interactive", "complete") and body_len >= 120):
                return cur_url, cur_title
        except Exception:
            continue
    return cur_url, cur_title


# ------------------------------------------------------------------ Windows Native CDP Pipe (zero TCP / WFP-proof)

class _WindowsCdpPipe:
    """Chromium CDP client over Win32 anonymous pipes (`--remote-debugging-pipe`, fd 3/4).

    Completely bypasses loopback TCP/WebSockets so corporate WFP/DLP network drivers
    on Windows cannot drop CDP frames, with ~15-30ms per call and zero port conflicts.
    """

    def __init__(self, exe: str, initial_url: str = "about:blank", *, profile_dir: Path | None = None) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32 = kernel32
        self._wintypes = wintypes
        HANDLE_FLAG_INHERIT = 0x0001
        FOPEN_FPIPE = 0x01 | 0x08

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", wintypes.LPVOID),
                ("bInheritHandle", wintypes.BOOL),
            ]

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
            ]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
            ]

        kernel32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD]
        kernel32.CreatePipe.restype = wintypes.BOOL
        kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        kernel32.SetHandleInformation.restype = wintypes.BOOL
        kernel32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(SECURITY_ATTRIBUTES), ctypes.POINTER(SECURITY_ATTRIBUTES),
            wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
            ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
        ]
        kernel32.CreateProcessW.restype = wintypes.BOOL
        kernel32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        kernel32.WriteFile.restype = wintypes.BOOL
        kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        def _make_pipe():
            r, w = wintypes.HANDLE(), wintypes.HANDLE()
            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
            if not kernel32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
                raise OSError(f"CreatePipe failed: {ctypes.get_last_error()}")
            return r, w

        in_r, in_w = _make_pipe()
        out_r, out_w = _make_pipe()
        kernel32.SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0)
        kernel32.SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0)

        ptr_fmt = "Q" if ctypes.sizeof(ctypes.c_void_p) == 8 else "I"
        inv = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1
        reserved = struct.pack("<I5B", 5, 0, 0, 0, FOPEN_FPIPE, FOPEN_FPIPE) + struct.pack(
            f"<{ptr_fmt * 5}", inv, inv, inv, int(in_r.value), int(out_w.value)
        )
        res_arr = (ctypes.c_byte * len(reserved)).from_buffer_copy(reserved)

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.cbReserved2 = len(reserved)
        si.lpReserved2 = res_arr
        pi = PROCESS_INFORMATION()

        profile = profile_dir if profile_dir is not None else _browser_profile_dir(exe, "pipe")
        profile.mkdir(parents=True, exist_ok=True)
        self.profile_dir = profile
        cmdline = subprocess.list2cmdline([
            exe,
            "--remote-debugging-pipe",
            "--do-not-de-elevate",
            "--disable-background-mode",
            "--no-service-autorun",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-fre",
            _norm_url(initial_url),
        ])
        ok = kernel32.CreateProcessW(
            None, ctypes.create_unicode_buffer(cmdline), None, None, True, 0, None, None, ctypes.byref(si), ctypes.byref(pi)
        )
        kernel32.CloseHandle(in_r)
        kernel32.CloseHandle(out_w)
        if not ok:
            kernel32.CloseHandle(in_w)
            kernel32.CloseHandle(out_r)
            raise OSError(f"CreateProcessW failed: {ctypes.get_last_error()}")

        self._hproc = pi.hProcess
        self._hthread = pi.hThread
        self._in_w = in_w
        self._out_r = out_r
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, list[Any]] = {}
        self._sessions: dict[str, str] = {}
        self._seq = 0
        self._closed = False
        self.browser_name = ""
        self.exe = exe
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True, name="mydive-cdp-pipe")
        self._reader_thread.start()

        try:
            ver = self.call("Browser.getVersion", {}, timeout=8.0)
            self.browser_name = str(ver.get("product") or "Chromium (Pipe)")
        except Exception:
            self.close()
            raise

    def is_alive(self) -> bool:
        if self._closed:
            return False
        # WAIT_TIMEOUT (258) means process is still running.
        return int(self._k32.WaitForSingleObject(self._hproc, 0)) == 258

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for h in (self._in_w, self._out_r, self._hthread, self._hproc):
            try:
                self._k32.CloseHandle(h)
            except Exception:
                pass
        with self._lock:
            for box in self._pending.values():
                box[1].set()
            self._pending.clear()

    def _reader_loop(self) -> None:
        import ctypes

        buf = bytearray()
        chunk = ctypes.create_string_buffer(65536)
        nread = self._wintypes.DWORD(0)
        while not self._closed:
            ok = self._k32.ReadFile(self._out_r, chunk, 65536, ctypes.byref(nread), None)
            if not ok or nread.value <= 0:
                break
            buf.extend(chunk.raw[: nread.value])
            while True:
                idx = buf.find(0)
                if idx < 0:
                    break
                raw = bytes(buf[:idx])
                del buf[: idx + 1]
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                mid = msg.get("id")
                if mid is not None:
                    with self._lock:
                        box = self._pending.pop(mid, None)
                    if box is not None:
                        box[0] = msg
                        box[1].set()
        self._closed = True
        with self._lock:
            for box in self._pending.values():
                box[1].set()
            self._pending.clear()

    def call(self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
        import ctypes

        if self._closed or not self.is_alive():
            raise RuntimeError("CDP pipe browser is not running")
        with self._lock:
            self._seq += 1
            mid = self._seq
            ev = threading.Event()
            box: list[Any] = [None, ev]
            self._pending[mid] = box
        payload: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\x00"
        nw = self._wintypes.DWORD(0)
        with self._write_lock:
            ok = self._k32.WriteFile(self._in_w, data, len(data), ctypes.byref(nw), None)
        if not ok:
            with self._lock:
                self._pending.pop(mid, None)
            raise RuntimeError(f"CDP pipe write failed: {ctypes.get_last_error()}")
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(mid, None)
            raise TimeoutError(f"CDP pipe call timeout: {method}")
        msg = box[0]
        if not isinstance(msg, dict):
            raise RuntimeError("CDP pipe closed while waiting for response")
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
        return msg.get("result") or {}

    def list_tabs(self) -> list[dict[str, Any]]:
        res = self.call("Target.getTargets", {}, timeout=4.0)
        tabs: list[dict[str, Any]] = []
        for item in res.get("targetInfos") or []:
            if item.get("type") != "page":
                continue
            url = str(item.get("url") or "")
            if url.startswith(("devtools://", "chrome-extension://")):
                continue
            tabs.append({
                "id": str(item.get("targetId") or ""),
                "title": str(item.get("title") or "")[:120],
                "url": url[:300],
            })
        return tabs

    def _session_for(self, target_id: str) -> str:
        sid = self._sessions.get(target_id)
        if sid:
            return sid
        res = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True}, timeout=4.0)
        sid = str(res.get("sessionId") or "")
        if not sid:
            raise RuntimeError(f"Target.attachToTarget returned no sessionId for {target_id}")
        self._sessions[target_id] = sid
        return sid

    def tab_call(self, target_id: str, method: str, params: dict[str, Any] | None = None, *, timeout: float = 8.0) -> dict[str, Any]:
        sid = self._session_for(target_id)
        try:
            return self.call(method, params, session_id=sid, timeout=timeout)
        except Exception:
            # Session may have been detached after navigation; re-attach once.
            self._sessions.pop(target_id, None)
            sid = self._session_for(target_id)
            return self.call(method, params, session_id=sid, timeout=timeout)

    def wait_ready(self, target_id: str, fallback_url: str, fallback_title: str, *, max_wait: float = 4.8) -> tuple[str, str]:
        if not target_id or fallback_url == "about:blank":
            return fallback_url, fallback_title
        deadline = time.monotonic() + max_wait
        cur_url, cur_title = fallback_url, fallback_title
        while time.monotonic() < deadline:
            time.sleep(0.25)
            try:
                st = self.tab_call(
                    target_id,
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "JSON.stringify({ready: document.readyState, url: location.href, "
                            "title: document.title, len: (document.body?.innerText || '').trim().length})"
                        ),
                        "returnByValue": True,
                    },
                    timeout=2.5,
                )
                val = json.loads((st.get("result") or {}).get("value") or "{}")
                cur_url = str(val.get("url") or cur_url)
                cur_title = str(val.get("title") or cur_title)
                ready = str(val.get("ready") or "")
                body_len = int(val.get("len") or 0)
                if (ready == "complete" and body_len >= 40) or (ready in ("interactive", "complete") and body_len >= 120):
                    return cur_url, cur_title
            except Exception:
                continue
        return cur_url, cur_title


_WIN_PIPE: _WindowsCdpPipe | None = None
_WIN_PIPES: dict[str, _WindowsCdpPipe] = {}
_WIN_PIPE_LOCK = threading.Lock()
_WIN_PIPE_FAILED_AT: dict[str, float] = {}
_WIN_PIPE_COOLDOWN_S = 60.0


def _pipe_in_cooldown(key: str) -> bool:
    t = _WIN_PIPE_FAILED_AT.get(key or "default")
    return t is not None and (time.monotonic() - t) < _WIN_PIPE_COOLDOWN_S


def _is_pipe_transport_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(
        tok in low
        for tok in ("cdp pipe", "createprocessw", "管道未启动", "not running", "timeout", "closed while waiting")
    )


def _prune_stale_pipe_profiles(slug: str, max_age_s: float = 86400.0) -> None:
    base = Path.home() / ".config" / "mydive"
    prefix = f"cdp-pipe-{slug}-"
    now = time.time()
    try:
        for entry in base.iterdir():
            if not entry.is_dir() or not entry.name.startswith(prefix):
                continue
            try:
                if now - entry.stat().st_mtime > max_age_s:
                    shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                continue
    except Exception:
        pass


def _spawn_win_pipe_with_retry(exe: str, url: str) -> _WindowsCdpPipe:
    slug = _chromium_slug(exe)
    _prune_stale_pipe_profiles(slug)
    default_profile = _browser_profile_dir(exe, "pipe")
    try:
        return _WindowsCdpPipe(exe, initial_url=url, profile_dir=default_profile)
    except Exception as first_exc:
        fresh_profile = Path.home() / ".config" / "mydive" / f"cdp-pipe-{slug}-{os.getpid()}-{int(time.time()) % 10000}"
        fresh_profile.mkdir(parents=True, exist_ok=True)
        try:
            sys.stderr.write(
                f"[mydive] win CDP pipe retry with isolated profile {fresh_profile.name} after: {first_exc}\n"
            )
        except Exception:
            pass
        return _WindowsCdpPipe(exe, initial_url=url, profile_dir=fresh_profile)


def _get_win_pipe(*, create: bool = False, url: str = "about:blank", prefer: str = "") -> tuple[_WindowsCdpPipe | None, bool]:
    """Return active `_WindowsCdpPipe` per browser slug on Windows, optionally spawning one."""
    global _WIN_PIPE
    if sys.platform != "win32":
        return None, False
    pref = (prefer or "").strip().lower()
    with _WIN_PIPE_LOCK:
        # Clean up dead pipes first.
        for k in list(_WIN_PIPES.keys()):
            p = _WIN_PIPES[k]
            if not p.is_alive():
                p.close()
                _WIN_PIPES.pop(k, None)
                if _WIN_PIPE is p:
                    _WIN_PIPE = None

        if pref in ("edge", "chrome", "brave"):
            existing = _WIN_PIPES.get(pref)
            if existing is not None:
                _WIN_PIPE = existing
                return existing, False
        elif _WIN_PIPES:
            # Prefer last active alive pipe when browser is "auto" / unspecified.
            if _WIN_PIPE is not None and _WIN_PIPE.is_alive():
                return _WIN_PIPE, False
            any_pipe = next(iter(_WIN_PIPES.values()))
            _WIN_PIPE = any_pipe
            return any_pipe, False

        if not create:
            return None, False
        exe = _find_chromium_binary(pref)
        if not exe:
            raise RuntimeError("未找到 Chrome / Edge / Brave 浏览器")
        slug = _chromium_slug(exe)
        pipe = _spawn_win_pipe_with_retry(exe, url)
        _WIN_PIPES[slug] = pipe
        _WIN_PIPE = pipe
        _WIN_PIPE_FAILED_AT.pop(pref or "default", None)
        _WIN_PIPE_FAILED_AT.pop(slug, None)
        return pipe, True


def _win_pipe_action_sync(action: str, args: dict[str, Any], prefer_bin: str) -> dict[str, Any]:
    tab_id = args.get("tab_id") or None
    if action == "launch":
        target_url = _norm_url(str(args.get("url") or "about:blank"))
        pipe, launched = _get_win_pipe(create=True, url=target_url, prefer=prefer_bin)
        assert pipe is not None
        return {
            "ok": True,
            "browser_kind": "chromium",
            "transport": "pipe",
            "browser": pipe.browser_name,
            "launched": launched,
        }
    if action == "tabs":
        pipe, _ = _get_win_pipe(create=False, prefer=prefer_bin)
        if pipe is None:
            return {"ok": False, "browser_kind": "chromium", "tabs": [], "error": "浏览器直连管道未启动"}
        return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "tabs": pipe.list_tabs()}
    if action == "open":
        target_url = _norm_url(str(args.get("url") or "about:blank"))
        pipe, launched = _get_win_pipe(create=True, url=target_url, prefer=prefer_bin)
        assert pipe is not None
        if launched:
            # Initial tab already navigated to target_url; wait for page target to appear and settle.
            deadline = time.monotonic() + 5.0
            tabs: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                tabs = pipe.list_tabs()
                if any(not _is_internal_url(t["url"]) for t in tabs) or tabs:
                    break
                time.sleep(0.15)
            tab = _pick_tab(tabs, None)
            cur_url, cur_title = pipe.wait_ready(tab["id"], tab["url"] or target_url, tab["title"])
            return {
                "ok": True,
                "browser_kind": "chromium",
                "transport": "pipe",
                "tab_id": tab["id"],
                "url": cur_url,
                "title": cur_title,
            }
        # Reuse existing pipe: if only a blank/internal tab exists, navigate it; else create a new tab.
        tabs = pipe.list_tabs()
        if len(tabs) == 1 and _is_internal_url(tabs[0]["url"]) and target_url != "about:blank":
            tab = tabs[0]
            pipe.tab_call(tab["id"], "Page.navigate", {"url": target_url})
            cur_url, cur_title = pipe.wait_ready(tab["id"], target_url, tab["title"])
            return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "tab_id": tab["id"], "url": cur_url, "title": cur_title}
        created = pipe.call("Target.createTarget", {"url": target_url}, timeout=6.0)
        tid = str(created.get("targetId") or "")
        if not tid:
            raise RuntimeError("Target.createTarget failed")
        try:
            pipe.call("Target.activateTarget", {"targetId": tid}, timeout=3.0)
        except Exception:
            pass
        cur_url, cur_title = pipe.wait_ready(tid, target_url, "")
        return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "tab_id": tid, "url": cur_url, "title": cur_title}
    if action == "navigate":
        target_url = _norm_url(str(args.get("url") or ""))
        pipe, launched = _get_win_pipe(create=True, url=target_url, prefer=prefer_bin)
        assert pipe is not None
        tabs = pipe.list_tabs()
        if not tabs:
            return _win_pipe_action_sync("open", args, prefer_bin)
        tab = _pick_tab(tabs, tab_id)
        if not launched:
            pipe.tab_call(tab["id"], "Page.navigate", {"url": target_url})
        cur_url, cur_title = pipe.wait_ready(tab["id"], target_url, tab["title"])
        return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "tab_id": tab["id"], "url": cur_url, "title": cur_title}
    if action == "close":
        pipe, _ = _get_win_pipe(create=False, prefer=prefer_bin)
        if pipe is None:
            return {"ok": False, "error": "浏览器直连管道未启动"}
        tabs = pipe.list_tabs()
        tab = _pick_tab(tabs, tab_id)
        pipe.call("Target.closeTarget", {"targetId": tab["id"]}, timeout=4.0)
        pipe._sessions.pop(tab["id"], None)
        return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "closed": tab["id"]}

    pipe, _ = _get_win_pipe(create=False, prefer=prefer_bin)
    if pipe is None:
        return {"ok": False, "error": "浏览器直连管道未启动，请先执行 browser \"open https://...\""}
    tabs = pipe.list_tabs()
    tab = _pick_tab(tabs, tab_id)
    if action == "read":
        res = pipe.tab_call(tab["id"], "Runtime.evaluate", {"expression": _READ_JS, "returnByValue": True}, timeout=8.0)
        raw = (res.get("result") or {}).get("value") or "{}"
        data = json.loads(raw) if isinstance(raw, str) else {}
        text = str(data.get("text") or "")
        max_chars = int(args.get("max_chars") or 3600)
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        return {
            "ok": True,
            "browser_kind": "chromium",
            "transport": "pipe",
            "tab_id": tab["id"],
            "url": str(data.get("url") or tab["url"]),
            "title": str(data.get("title") or tab["title"]),
            "text": text,
            "elements": data.get("elements") or [],
            "challenge_widget": str(data.get("challenge_widget") or ""),
        }
    if action == "click":
        res = pipe.tab_call(
            tab["id"],
            "Runtime.evaluate",
            {"expression": _click_js(str(args.get("selector") or ""), str(args.get("text") or "")), "returnByValue": True},
            timeout=6.0,
        )
        return {"browser_kind": "chromium", "transport": "pipe", **json.loads((res.get("result") or {}).get("value") or '{"ok":false}')}
    if action == "fill":
        res = pipe.tab_call(
            tab["id"],
            "Runtime.evaluate",
            {
                "expression": _fill_js(
                    str(args.get("selector") or ""),
                    str(args.get("text") or args.get("value") or ""),
                    bool(args.get("submit", False)),
                ),
                "returnByValue": True,
            },
            timeout=6.0,
        )
        return {"browser_kind": "chromium", "transport": "pipe", **json.loads((res.get("result") or {}).get("value") or '{"ok":false}')}
    if action == "eval":
        res = pipe.tab_call(
            tab["id"],
            "Runtime.evaluate",
            {"expression": str(args.get("js") or args.get("expression") or ""), "returnByValue": True, "awaitPromise": True},
            timeout=8.0,
        )
        if "exceptionDetails" in res:
            return {"ok": False, "browser_kind": "chromium", "transport": "pipe", "error": str(res["exceptionDetails"].get("text") or "JS error")}
        return {"ok": True, "browser_kind": "chromium", "transport": "pipe", "value": (res.get("result") or {}).get("value")}
    return {"ok": False, "error": f"unknown browser action: {action}"}


async def _ensure_cdp_port(preferred: int | None = None, *, auto_launch: bool = True, prefer_bin: str = "") -> int:
    port, _ = await asyncio.to_thread(discover_cdp_port, preferred, browser=prefer_bin)
    if port:
        return port
    if not auto_launch:
        raise RuntimeError("未检测到已开启 CDP 的 Chrome/Edge（可先启动或加 --remote-debugging-port=9222）")
    res = await asyncio.to_thread(launch_cdp_browser, preferred, prefer=prefer_bin)
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "无法启动 Chrome/Edge CDP"))
    return int(res["port"])


# ------------------------------------------------------------------ Firefox BiDi (macOS & Windows)

def _firefox_port(preferred: int | None = None) -> int:
    for p in (preferred, os.environ.get("MYDIVE_FIREFOX_PORT"), DEFAULT_FIREFOX_PORT):
        try:
            n = int(p)  # type: ignore[arg-type]
            if 1024 <= n <= 65535:
                return n
        except (TypeError, ValueError):
            continue
    return DEFAULT_FIREFOX_PORT


def _tcp_open(port: int, timeout: float = 0.25) -> bool:
    import socket

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def launch_firefox_bidi(port: int | None = None, *, url: str = "about:blank") -> dict[str, Any]:
    p = _firefox_port(port)
    if _tcp_open(p):
        return {"ok": True, "browser_kind": "firefox", "port": p, "browser": "Firefox (BiDi)", "launched": False}
    exe = _find_firefox_binary()
    if not exe:
        return {"ok": False, "error": "未找到 Firefox 浏览器"}
    profile = Path.home() / ".config" / "mydive" / "firefox-bidi-profile"
    profile.mkdir(parents=True, exist_ok=True)
    _spawn_detached([exe, f"--remote-debugging-port={p}", "-profile", str(profile), "-no-remote", _norm_url(url)])
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if _tcp_open(p):
            return {"ok": True, "browser_kind": "firefox", "port": p, "browser": "Firefox (BiDi)", "launched": True}
        time.sleep(0.25)
    return {"ok": False, "error": f"已启动 Firefox 但 BiDi 端口 {p} 未就绪"}


async def _bidi_session(port: int, fn, timeout: float = 12.0) -> Any:
    """Open one WebDriver BiDi session to Firefox, run `await fn(send)`, then cleanly end session."""
    import websockets

    ws_url = f"ws://127.0.0.1:{port}/session"
    async with asyncio.timeout(timeout):
        async with websockets.connect(ws_url, **_ws_connect_kwargs()) as ws:
            seq = 0

            async def send(method: str, params: dict[str, Any]) -> Any:
                nonlocal seq
                seq += 1
                my_id = seq
                await ws.send(json.dumps({"id": my_id, "method": method, "params": params}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == my_id:
                        if msg.get("type") == "error":
                            raise RuntimeError(str(msg.get("message") or msg.get("error") or "BiDi error"))
                        return msg.get("result") or {}

            await send("session.new", {"capabilities": {}})
            try:
                return await fn(send)
            finally:
                try:
                    await send("session.end", {})
                except Exception:
                    pass


def _bidi_unwrap(res: dict[str, Any]) -> Any:
    if res.get("type") == "exception":
        det = res.get("exceptionDetails") or {}
        raise RuntimeError(str(det.get("text") or "Firefox JS exception"))
    val = res.get("result") or {}
    return val.get("value")


async def _firefox_action(action: str, args: dict[str, Any]) -> dict[str, Any]:
    port = _firefox_port(args.get("port"))
    if action == "status":
        up = await asyncio.to_thread(_tcp_open, port)
        if not up:
            return {"available": False, "browser_kind": "firefox", "port": None, "browser": "", "tabs": [], "installed": bool(_find_firefox_binary())}
        try:
            tree = await _bidi_session(port, lambda s: s("browsingContext.getTree", {}), timeout=4.0)
            tabs = [{"id": str(i), "url": str(c.get("url") or "")[:300], "title": ""} for i, c in enumerate(tree.get("contexts", []))]
            return {"available": True, "browser_kind": "firefox", "port": port, "browser": "Firefox (BiDi)", "tabs": tabs}
        except Exception:
            return {"available": False, "browser_kind": "firefox", "port": None, "browser": "", "tabs": []}
    if action == "launch":
        if sys.platform == "darwin" and not args.get("isolated"):
            return await _mac_firefox_user_action("open", args)
        return await asyncio.to_thread(launch_firefox_bidi, port, url=str(args.get("url") or "about:blank"))
    if not await asyncio.to_thread(_tcp_open, port):
        if sys.platform == "darwin" and not args.get("isolated"):
            return await _mac_firefox_user_action(action, args)
        if action in ("open", "navigate"):
            res = await asyncio.to_thread(launch_firefox_bidi, port, url=str(args.get("url") or "about:blank"))
            if not res.get("ok"):
                return res
            await asyncio.sleep(0.8)
            return {"ok": True, "browser_kind": "firefox", "tab_id": "0", "url": _norm_url(str(args.get("url") or "")), "title": ""}
        return {"ok": False, "error": f"Firefox BiDi 未运行（端口 {port}），请先执行 browser(action='open', browser='firefox', url=...) 启动"}

    tab_id = str(args.get("tab_id") or "").strip()

    async def _run(send):
        if action == "tabs":
            tree = await send("browsingContext.getTree", {})
            tabs = [{"id": str(i), "url": str(c.get("url") or "")[:300], "title": ""} for i, c in enumerate(tree.get("contexts", []))]
            return {"ok": True, "browser_kind": "firefox", "port": port, "tabs": tabs}
        if action == "open":
            target_url = _norm_url(str(args.get("url") or "about:blank"))
            created = await send("browsingContext.create", {"type": "tab"})
            cid = str(created.get("context") or "")
            if target_url != "about:blank" and cid:
                await send("browsingContext.navigate", {"context": cid, "url": target_url, "wait": "interactive"})
            tree = await send("browsingContext.getTree", {})
            ctxs = tree.get("contexts") or []
            idx = next((i for i, c in enumerate(ctxs) if c.get("context") == cid), max(0, len(ctxs) - 1))
            return {"ok": True, "browser_kind": "firefox", "tab_id": str(idx), "url": target_url, "title": ""}

        tree = await send("browsingContext.getTree", {})
        ctxs = tree.get("contexts") or []
        if not ctxs:
            return {"ok": False, "error": "Firefox 当前没有打开的标签页"}
        chosen_idx = int(tab_id) if tab_id.isdigit() and 0 <= int(tab_id) < len(ctxs) else 0
        chosen = ctxs[chosen_idx]
        cid = str(chosen["context"])

        if action == "navigate":
            target_url = _norm_url(str(args.get("url") or ""))
            await send("browsingContext.navigate", {"context": cid, "url": target_url, "wait": "interactive"})
            return {"ok": True, "browser_kind": "firefox", "tab_id": str(chosen_idx), "url": target_url, "title": ""}
        if action == "close":
            await send("browsingContext.close", {"context": cid})
            return {"ok": True, "browser_kind": "firefox", "closed": str(chosen_idx)}

        if action == "read":
            expr = _READ_JS
        elif action == "click":
            expr = _click_js(str(args.get("selector") or ""), str(args.get("text") or ""))
        elif action == "fill":
            expr = _fill_js(str(args.get("selector") or ""), str(args.get("text") or args.get("value") or ""), bool(args.get("submit", False)))
        elif action == "eval":
            expr = str(args.get("js") or args.get("expression") or "")
        else:
            return {"ok": False, "error": f"unknown firefox action: {action}"}

        eval_res = await send(
            "script.evaluate",
            {"expression": expr, "target": {"context": cid}, "awaitPromise": True, "resultOwnership": "none"},
        )
        val = _bidi_unwrap(eval_res)
        if action == "eval":
            return {"ok": True, "browser_kind": "firefox", "tab_id": str(chosen_idx), "value": val}
        data = json.loads(val) if isinstance(val, str) else {}
        if action == "read":
            text = str(data.get("text") or "")
            max_chars = int(args.get("max_chars") or 3200)
            if len(text) > max_chars:
                text = text[:max_chars] + "…"
            return {
                "ok": True,
                "browser_kind": "firefox",
                "tab_id": str(chosen_idx),
                "url": str(data.get("url") or chosen.get("url") or ""),
                "title": str(data.get("title") or ""),
                "text": text,
                "elements": data.get("elements") or [],
                "challenge_widget": str(data.get("challenge_widget") or ""),
            }
        return {"browser_kind": "firefox", "tab_id": str(chosen_idx), **(data if isinstance(data, dict) else {"ok": False})}

    return await _bidi_session(port, _run)


# ------------------------------------------------------------------ macOS Logged-In User Browsers (Firefox & Chromium AppleScript)

_MAC_BUNDLE_TO_BROWSER: dict[str, str] = {
    "org.mozilla.firefox": "firefox",
    "com.google.chrome": "chrome",
    "com.apple.safari": "safari",
    "com.microsoft.edgemac": "edge",
    "com.brave.browser": "brave",
    "company.thebrowser.browser": "arc",
}
_MAC_CHROMIUM_APPS: dict[str, str] = {
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "brave": "Brave Browser",
    "arc": "Arc",
    "chromium": "Google Chrome",
}


def _mac_default_browser() -> str:
    """Return user's macOS default HTTPS browser slug ('firefox', 'chrome', 'safari', ...) or ''."""
    if sys.platform != "darwin":
        return ""
    try:
        import plistlib

        p = Path.home() / "Library" / "Preferences" / "com.apple.LaunchServices" / "com.apple.launchservices.secure.plist"
        if not p.is_file():
            return ""
        with p.open("rb") as f:
            data = plistlib.load(f)
        for h in data.get("LSHandlers", []):
            if str(h.get("LSHandlerURLScheme") or "").lower() in ("https", "http"):
                bid = str(h.get("LSHandlerRoleAll") or "").lower()
                if bid in _MAC_BUNDLE_TO_BROWSER:
                    return _MAC_BUNDLE_TO_BROWSER[bid]
    except Exception:
        pass
    return ""


def _running_mac_browsers() -> list[str]:
    """Return list of currently running user browsers on macOS (frontmost first if any)."""
    if sys.platform != "darwin":
        return []
    order = [
        ("com.google.Chrome", "chrome"),
        ("org.mozilla.firefox", "firefox"),
        ("com.apple.Safari", "safari"),
        ("com.microsoft.edgemac", "edge"),
        ("com.brave.Browser", "brave"),
        ("company.thebrowser.Browser", "arc"),
    ]
    running: list[str] = []
    for bid, slug in order:
        try:
            r = subprocess.run(
                ["/usr/bin/lsappinfo", "find", f"bundleid={bid}"],
                capture_output=True, text=True, timeout=1.2, check=False,
            )
            if r.returncode == 0 and "ASN:" in (r.stdout or ""):
                running.append(slug)
        except Exception:
            continue
    # Promote frontmost browser if a browser is currently active
    try:
        front = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "bundleid", "front"],
            capture_output=True, text=True, timeout=1.2, check=False,
        )
        m = (front.stdout or "").lower()
        for bid_low, slug in _MAC_BUNDLE_TO_BROWSER.items():
            if bid_low in m and slug in running:
                running.remove(slug)
                running.insert(0, slug)
                break
    except Exception:
        pass
    return running


async def _mac_firefox_user_action(action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Operate inside the user's real logged-in Firefox on macOS without spawning a blank profile."""
    if action in ("open", "navigate", "launch"):
        target_url = _norm_url(str(args.get("url") or "about:blank"))
        cmd = ["/usr/bin/open", "-a", "Firefox"]
        if args.get("background"):
            cmd.insert(1, "-g")
        if target_url and target_url != "about:blank":
            cmd.append(target_url)
        r = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=6.0)
        if r.returncode != 0:
            return {"ok": False, "browser_kind": "firefox-user", "error": (r.stderr or "无法打开 Firefox").strip()[:180]}
        await asyncio.sleep(0.55)
        return {
            "ok": True,
            "browser_kind": "firefox-user",
            "opened_in_user_browser": True,
            "url": target_url,
            "note": "已在用户已登录的 Firefox 主浏览器中打开新标签页（保留全部登录态与数据）。请直接结合屏幕画面读取或用 act/scan_scroll 操作，不要另开空白浏览器。",
        }
    return {
        "ok": False,
        "use_screen": True,
        "browser_kind": "firefox-user",
        "error": "当前使用用户已登录的 Firefox（未开启 BiDi 调试端口），已避免另开无登录数据的空白浏览器；请直接观察当前屏幕内容，并用 act / scan_scroll 交互。",
    }


def _mac_chromium_app_name(target: str) -> str:
    t = (target or "").strip().lower()
    if t in _MAC_CHROMIUM_APPS and t != "chromium":
        return _MAC_CHROMIUM_APPS[t]
    running = _running_mac_browsers()
    for slug in running:
        if slug in ("chrome", "edge", "brave", "arc"):
            return _MAC_CHROMIUM_APPS[slug]
    for slug, app_name in (("chrome", "Google Chrome"), ("edge", "Microsoft Edge"), ("brave", "Brave Browser"), ("arc", "Arc")):
        if os.path.exists(f"/Applications/{app_name}.app"):
            return app_name
    return "Google Chrome"


async def _mac_chromium_applescript_action(target: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Control the user's real logged-in Chrome/Edge/Brave/Arc on macOS via AppleScript (no blank profile)."""
    app_name = _mac_chromium_app_name(target)
    kind = f"{target or 'chrome'}-user"
    if action in ("open", "launch"):
        target_url = _norm_url(str(args.get("url") or "about:blank"))
        script = f'''
on run argv
  set targetUrl to item 1 of argv
  tell application "{app_name}"
    if (count of windows) = 0 then
      make new window
      set URL of active tab of front window to targetUrl
    else
      make new tab at end of tabs of front window with properties {{URL:targetUrl}}
    end if
    set tUrl to URL of active tab of front window
    set tTitle to title of active tab of front window
    return tUrl & "||" & tTitle
  end tell
end run'''
        out = await asyncio.to_thread(_osascript_sync, script, [target_url])
        await asyncio.sleep(0.55)
        u, _, title = out.partition("||")
        return {
            "ok": True,
            "browser_kind": kind,
            "opened_in_user_browser": True,
            "url": u or target_url,
            "title": title,
        }
    if action == "navigate":
        target_url = _norm_url(str(args.get("url") or ""))
        script = f'''
on run argv
  set targetUrl to item 1 of argv
  tell application "{app_name}"
    if (count of windows) = 0 then make new window
    set URL of active tab of front window to targetUrl
    return URL of active tab of front window
  end tell
end run'''
        u = await asyncio.to_thread(_osascript_sync, script, [target_url])
        await asyncio.sleep(0.55)
        return {"ok": True, "browser_kind": kind, "opened_in_user_browser": True, "url": u or target_url}
    if action == "tabs":
        script = f'''
tell application "{app_name}"
  set out to ""
  repeat with wIdx from 1 to count of windows
    repeat with tIdx from 1 to count of tabs of window wIdx
      try
        set t to tab tIdx of window wIdx
        set out to out & wIdx & ":" & tIdx & "||" & (URL of t) & "||" & (title of t) & linefeed
      end try
    end repeat
  end repeat
  return out
end tell'''
        raw = await asyncio.to_thread(_osascript_sync, script)
        tabs = []
        for ln in raw.splitlines():
            parts = ln.split("||", 2)
            if len(parts) == 3:
                tabs.append({"id": parts[0], "url": parts[1][:300], "title": parts[2][:120]})
        return {"ok": True, "browser_kind": kind, "tabs": tabs}
    if action == "close":
        script = f'tell application "{app_name}" to close active tab of front window'
        await asyncio.to_thread(_osascript_sync, script)
        return {"ok": True, "browser_kind": kind}

    if action == "read":
        js = _READ_JS
    elif action == "click":
        js = _click_js(str(args.get("selector") or ""), str(args.get("text") or ""))
    elif action == "fill":
        js = _fill_js(str(args.get("selector") or ""), str(args.get("text") or args.get("value") or ""), bool(args.get("submit", False)))
    elif action == "eval":
        js = str(args.get("js") or args.get("expression") or "")
    else:
        return {"ok": False, "browser_kind": kind, "error": f"unknown browser action: {action}"}

    js_script = f'''
on run argv
  set jsCode to item 1 of argv
  tell application "{app_name}"
    if (count of windows) = 0 then error "没有打开的浏览器窗口"
    return execute active tab of front window javascript jsCode
  end tell
end run'''
    try:
        res = await asyncio.to_thread(_osascript_sync, js_script, [js], 10.0)
    except Exception as exc:
        msg = str(exc)
        if "Apple Events" in msg or "Apple 事件" in msg or "JavaScript" in msg:
            return {
                "ok": False,
                "use_screen": True,
                "browser_kind": kind,
                "error": f"已在用户已登录的 {app_name} 中打开页面，但未开启「视图 → 开发者 → 允许 Apple 事件中的 JavaScript」；请直接从当前屏幕画面读取并用 act/scan_scroll 操作，无需另开空白浏览器。",
            }
        return {"ok": False, "use_screen": True, "browser_kind": kind, "error": msg[:220]}
    if action == "eval":
        return {"ok": True, "browser_kind": kind, "value": res}
    data = json.loads(res) if isinstance(res, str) and res.startswith("{") else {}
    if action == "read":
        text = str(data.get("text") or "")
        max_chars = int(args.get("max_chars") or 3200)
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        return {
            "ok": True,
            "browser_kind": kind,
            "url": str(data.get("url") or ""),
            "title": str(data.get("title") or ""),
            "text": text,
            "elements": data.get("elements") or [],
        }
    return {"browser_kind": kind, **(data if isinstance(data, dict) else {"ok": False})}


# ------------------------------------------------------------------ macOS Safari (AppleScript)

def _osascript_sync(script: str, args: list[str] | None = None, timeout: float = 8.0) -> str:
    cmd = ["/usr/bin/osascript", "-"] + [str(a) for a in (args or [])]
    r = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "osascript failed").strip()[:240])
    return r.stdout.strip()


def _parse_safari_tab_id(tab_id: str | None) -> tuple[int, int]:
    if tab_id and ":" in tab_id:
        a, b = tab_id.split(":", 1)
        if a.isdigit() and b.isdigit():
            return max(1, int(a)), max(1, int(b))
    return 1, 0


async def _safari_action(action: str, args: dict[str, Any]) -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"ok": False, "error": "Safari 仅支持 macOS"}
    if action == "status":
        script = r'''
if application "Safari" is running then
  tell application "Safari"
    set out to ""
    repeat with wIdx from 1 to count of windows
      try
        repeat with tIdx from 1 to count of tabs of window wIdx
          set t to tab tIdx of window wIdx
          set out to out & wIdx & ":" & tIdx & tab & (name of t) & tab & (URL of t) & linefeed
        end repeat
      end try
    end repeat
    return out
  end tell
else
  return "__NOT_RUNNING__"
end if
'''
        try:
            raw = await asyncio.to_thread(_osascript_sync, script)
        except Exception as exc:
            return {"available": False, "browser_kind": "safari", "browser": "Safari", "tabs": [], "error": str(exc)}
        if raw == "__NOT_RUNNING__":
            return {"available": True, "running": False, "browser_kind": "safari", "browser": "Safari", "tabs": []}
        tabs = []
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                tabs.append({"id": parts[0], "title": parts[1][:120], "url": parts[2][:300]})
        return {"available": True, "running": True, "browser_kind": "safari", "browser": "Safari", "tabs": tabs[:20]}

    if action == "tabs":
        st = await _safari_action("status", args)
        return {"ok": bool(st.get("available")), "browser_kind": "safari", "tabs": st.get("tabs") or []}

    if action in ("launch", "open"):
        url = _norm_url(str(args.get("url") or "about:blank"))
        script = r'''
on run argv
  set targetUrl to item 1 of argv
  tell application "Safari"
    if (count of windows) = 0 then
      make new document with properties {URL:targetUrl}
      set tIdx to 1
    else
      tell window 1
        set newTab to make new tab with properties {URL:targetUrl}
        set current tab to newTab
        set tIdx to index of newTab
      end tell
    end if
    return "1:" & tIdx
  end tell
end run
'''
        tid = await asyncio.to_thread(_osascript_sync, script, [url])
        await asyncio.sleep(0.5)
        return {"ok": True, "browser_kind": "safari", "tab_id": tid, "url": url, "title": ""}

    w_idx, t_idx = _parse_safari_tab_id(args.get("tab_id"))
    if action == "navigate":
        url = _norm_url(str(args.get("url") or ""))
        script = r'''
on run argv
  set targetUrl to item 1 of argv
  set wIdx to (item 2 of argv) as integer
  set tIdx to (item 3 of argv) as integer
  tell application "Safari"
    if (count of windows) = 0 then
      make new document with properties {URL:targetUrl}
      return "1:1"
    end if
    if tIdx > 0 then
      set URL of tab tIdx of window wIdx to targetUrl
      return (wIdx as text) & ":" & (tIdx as text)
    else
      set URL of current tab of window wIdx to targetUrl
      return (wIdx as text) & ":" & (index of current tab of window wIdx as text)
    end if
  end tell
end run
'''
        tid = await asyncio.to_thread(_osascript_sync, script, [url, str(w_idx), str(t_idx)])
        await asyncio.sleep(0.5)
        return {"ok": True, "browser_kind": "safari", "tab_id": tid, "url": url, "title": ""}

    if action == "close":
        script = r'''
on run argv
  set wIdx to (item 1 of argv) as integer
  set tIdx to (item 2 of argv) as integer
  tell application "Safari"
    if tIdx > 0 then
      close tab tIdx of window wIdx
    else
      close current tab of window wIdx
    end if
  end tell
  return "ok"
end run
'''
        await asyncio.to_thread(_osascript_sync, script, [str(w_idx), str(t_idx)])
        return {"ok": True, "browser_kind": "safari", "closed": f"{w_idx}:{t_idx}"}

    if action == "read":
        expr = _READ_JS
    elif action == "click":
        expr = _click_js(str(args.get("selector") or ""), str(args.get("text") or ""))
    elif action == "fill":
        expr = _fill_js(str(args.get("selector") or ""), str(args.get("text") or args.get("value") or ""), bool(args.get("submit", False)))
    elif action == "eval":
        expr = str(args.get("js") or args.get("expression") or "")
    else:
        return {"ok": False, "error": f"unknown safari action: {action}"}

    js_script = r'''
on run argv
  set jsCode to item 1 of argv
  set wIdx to (item 2 of argv) as integer
  set tIdx to (item 3 of argv) as integer
  tell application "Safari"
    if (count of windows) = 0 then error "Safari 没有打开的窗口"
    if tIdx > 0 then
      set targetTab to tab tIdx of window wIdx
    else
      set targetTab to current tab of window wIdx
    end if
    return do JavaScript jsCode in targetTab
  end tell
end run
'''
    try:
        raw = await asyncio.to_thread(_osascript_sync, js_script, [expr, str(w_idx), str(t_idx)])
    except Exception as exc:
        msg = str(exc)
        if "Allow JavaScript from Apple Events" in msg or "JavaScript" in msg:
            return {
                "ok": False,
                "browser_kind": "safari",
                "error": "Safari 未开启「允许来自 Apple 事件的 JavaScript」（请在 Safari 菜单栏：开发 → 勾选「允许来自 Apple 事件的 JavaScript」），或改用 Chrome/Edge/Firefox。",
            }
        return {"ok": False, "browser_kind": "safari", "error": msg}

    if action == "eval":
        return {"ok": True, "browser_kind": "safari", "value": raw}
    data = json.loads(raw) if raw.startswith("{") else {}
    if action == "read":
        text = str(data.get("text") or "")
        max_chars = int(args.get("max_chars") or 3200)
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        return {
            "ok": True,
            "browser_kind": "safari",
            "tab_id": f"{w_idx}:{t_idx}" if t_idx else "1:0",
            "url": str(data.get("url") or ""),
            "title": str(data.get("title") or ""),
            "text": text,
            "elements": data.get("elements") or [],
        }
    return {"browser_kind": "safari", **(data if isinstance(data, dict) else {"ok": False})}


# ------------------------------------------------------------------ Unified Multi-Browser API

async def cdp_status(preferred: int | None = None, *, browser: str = "auto") -> dict[str, Any]:
    b = (browser or "auto").strip().lower()
    if b == "safari":
        return await _safari_action("status", {})
    if b == "firefox":
        return await _firefox_action("status", {"port": preferred})
    chromium = {"available": False, "port": None, "browser": "", "tabs": []}
    if sys.platform == "win32":
        pipe, _ = await asyncio.to_thread(_get_win_pipe, prefer=b if b in ("chrome", "edge", "brave") else "")
        if pipe is not None:
            try:
                tabs = await asyncio.to_thread(pipe.list_tabs)
            except Exception:
                tabs = []
            chromium = {
                "available": True,
                "browser_kind": "chromium",
                "transport": "pipe",
                "port": None,
                "browser": pipe.browser_name,
                "tabs": tabs[:20],
            }
    if not chromium["available"]:
        port, info = await asyncio.to_thread(discover_cdp_port, preferred, browser=b if b in ("chrome", "edge", "brave") else "")
        if port:
            try:
                tabs = await asyncio.to_thread(_list_tabs_sync, port)
            except Exception:
                tabs = []
            chromium = {
                "available": True,
                "browser_kind": "chromium",
                "port": port,
                "browser": str(info.get("Browser") or ""),
                "tabs": [{k: v for k, v in t.items() if k != "ws"} for t in tabs[:20]],
            }
    if b in ("chrome", "edge", "chromium", "brave", "arc"):
        return chromium
    # auto: aggregate Chromium CDP + Firefox BiDi + macOS Safari
    ff = await _firefox_action("status", {})
    saf = await _safari_action("status", {}) if sys.platform == "darwin" else {"available": False, "tabs": []}
    if chromium["available"]:
        return {**chromium, "firefox": ff.get("available", False), "safari": bool(saf.get("running"))}
    if ff.get("available"):
        return {**ff, "chromium": False, "safari": bool(saf.get("running"))}
    if saf.get("running"):
        return {**saf, "chromium": False, "firefox": False}
    return {
        "available": False,
        "port": None,
        "browser": "",
        "tabs": [],
        "installed": {
            "chromium": bool(_find_chromium_binary()),
            "firefox": bool(_find_firefox_binary()),
            "safari": sys.platform == "darwin",
        },
    }


async def _pick_auto_browser(args: dict[str, Any]) -> str:
    explicit = str(args.get("browser") or "auto").strip().lower()
    if explicit in ("chrome", "edge", "chromium", "brave", "arc"):
        return explicit
    if explicit == "firefox":
        return "firefox"
    if explicit == "safari":
        return "safari"
    # Auto-select whichever browser engine is already live, else user's logged-in browser.
    if sys.platform == "win32":
        pipe, _ = await asyncio.to_thread(_get_win_pipe, prefer="")
        if pipe is not None:
            return "chromium"
    port, _ = await asyncio.to_thread(discover_cdp_port, args.get("port"))
    if port:
        return "chromium"
    if await asyncio.to_thread(_tcp_open, _firefox_port(None)):
        return "firefox"
    if sys.platform == "darwin":
        # Prefer the user's real logged-in browser on macOS (frontmost -> default HTTPS -> running)
        # instead of spawning a separate blank profile browser!
        running = await asyncio.to_thread(_running_mac_browsers)
        default_b = await asyncio.to_thread(_mac_default_browser)
        if running:
            # If default browser is running and no other browser is strictly frontmost, prefer default
            if default_b and default_b in running:
                front_check = await asyncio.to_thread(
                    subprocess.run,
                    ["/usr/bin/lsappinfo", "info", "-only", "bundleid", "front"],
                    capture_output=True, text=True, timeout=1.0, check=False,
                )
                front_low = (front_check.stdout or "").lower()
                if not any(bid in front_low for bid in _MAC_BUNDLE_TO_BROWSER):
                    return default_b
            return running[0]
        if default_b:
            return default_b
        st = await _safari_action("status", {})
        if st.get("running") and st.get("tabs"):
            return "safari"
    if _find_chromium_binary():
        return "chromium"
    if _find_firefox_binary():
        return "firefox"
    if sys.platform == "darwin":
        return "safari"
    return "chromium"


_FOREGROUND_ACTIONS = frozenset({"launch", "open", "navigate", "click", "fill"})


def _activate_browser_window(target: str) -> None:
    """Bring the controlled browser window to the foreground on macOS and Windows."""
    t = (target or "").strip().lower()
    try:
        if sys.platform == "darwin":
            bundle_map = {
                "firefox": ["org.mozilla.firefox"],
                "safari": ["com.apple.Safari"],
                "chrome": ["com.google.Chrome"],
                "edge": ["com.microsoft.edgemac"],
                "brave": ["com.brave.Browser"],
                "arc": ["company.thebrowser.Browser"],
                "chromium": [
                    "com.google.Chrome",
                    "com.microsoft.edgemac",
                    "com.brave.Browser",
                    "company.thebrowser.Browser",
                ],
            }
            bundles = bundle_map.get(t, [])
            for bid in bundles:
                try:
                    # Only activate an already-running browser bundle so we never spawn an extra browser.
                    chk = subprocess.run(
                        ["/usr/bin/lsappinfo", "find", f"bundleid={bid}"],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        check=False,
                    )
                    if chk.returncode == 0 and (chk.stdout or "").strip() and "ASN:" in chk.stdout:
                        subprocess.run(["/usr/bin/open", "-b", bid], capture_output=True, timeout=2.0, check=False)
                        return
                except Exception:
                    continue
        elif sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            exe_map = {
                "firefox": {"firefox.exe"},
                "chrome": {"chrome.exe"},
                "edge": {"msedge.exe"},
                "brave": {"brave.exe"},
                "chromium": {"msedge.exe", "chrome.exe", "brave.exe"},
            }
            wanted = exe_map.get(t, set())
            if not wanted:
                return
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            found_hwnd: list[int] = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _enum_cb(hwnd: int, _lp: int) -> bool:
                if not user32.IsWindowVisible(hwnd) or user32.GetWindowTextLengthW(hwnd) <= 0:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not pid.value:
                    return True
                h = kernel32.OpenProcess(0x1000, False, int(pid.value))
                if not h:
                    return True
                try:
                    buf = ctypes.create_unicode_buffer(512)
                    sz = wintypes.DWORD(len(buf))
                    if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                        if os.path.basename(buf.value).lower() in wanted:
                            found_hwnd.append(int(hwnd))
                            return False
                finally:
                    kernel32.CloseHandle(h)
                return True

            user32.EnumWindows(_enum_cb, 0)
            if not found_hwnd:
                return
            hwnd = found_hwnd[0]
            cur_hwnd = int(user32.GetForegroundWindow() or 0)
            if cur_hwnd == hwnd:
                return
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            my_tid = int(kernel32.GetCurrentThreadId())
            fg_tid = int(user32.GetWindowThreadProcessId(cur_hwnd, None)) if cur_hwnd else 0
            tgt_tid = int(user32.GetWindowThreadProcessId(hwnd, None))
            attached: list[tuple[int, int]] = []
            try:
                for other_tid in (fg_tid, tgt_tid):
                    if other_tid and other_tid != my_tid and (my_tid, other_tid) not in attached:
                        if user32.AttachThreadInput(my_tid, other_tid, True):
                            attached.append((my_tid, other_tid))
                user32.BringWindowToTop(hwnd)
                user32.SetActiveWindow(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                for a, b in reversed(attached):
                    try:
                        user32.AttachThreadInput(a, b, False)
                    except Exception:
                        pass
    except Exception:
        pass


async def browser_dispatch(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        return await cdp_status(args.get("port"), browser=str(args.get("browser") or "auto"))
    target = await _pick_auto_browser(args)
    bring_front = action in _FOREGROUND_ACTIONS and not bool(args.get("background", False))
    res = await _browser_dispatch_inner(action, target, args)
    if isinstance(res, dict):
        challenge = detect_human_verification(
            title=str(res.get("title") or ""),
            url=str(res.get("url") or ""),
            text=str(res.get("text") or ""),
            challenge_widget=str(res.get("challenge_widget") or ""),
        )
        if challenge:
            res["needs_human_action"] = True
            res["human_verification"] = challenge
            bring_front = True
    if bring_front and isinstance(res, dict) and (res.get("ok") or res.get("needs_human_action")):
        await asyncio.to_thread(_activate_browser_window, target)
    return res


async def _browser_dispatch_inner(action: str, target: str, args: dict[str, Any]) -> dict[str, Any]:
    if target == "safari":
        return await _safari_action(action, args)
    if target == "firefox":
        return await _firefox_action(action, args)

    # Chromium (Chrome / Edge / Brave / Arc) via CDP (or user's logged-in macOS browser via AppleScript)
    port = args.get("port")
    tab_id = args.get("tab_id") or None
    prefer_bin = target if target in ("chrome", "edge", "brave", "arc") else ""
    if sys.platform == "darwin" and not args.get("isolated"):
        existing_port, _ = await asyncio.to_thread(discover_cdp_port, port, browser=prefer_bin)
        if not existing_port:
            return await _mac_chromium_applescript_action(prefer_bin or "chrome", action, args)
    if sys.platform == "win32" and not port:
        # On Windows, ALWAYS prefer native anonymous-pipe CDP (`--remote-debugging-pipe`, fd 3/4)
        # with isolated per-browser profiles because corporate WFP/encryption drivers can stall
        # loopback TCP WebSocket frames even when HTTP 101 Upgrade succeeds. Only fall back to
        # loopback TCP CDP if pipe transport fails and enters cooldown.
        pipe_key = prefer_bin or "default"
        pipe, _ = await asyncio.to_thread(_get_win_pipe, prefer=prefer_bin)
        if pipe is not None or not _pipe_in_cooldown(pipe_key):
            try:
                pipe_res = await asyncio.to_thread(_win_pipe_action_sync, action, args, prefer_bin)
                if isinstance(pipe_res, dict) and pipe_res.get("ok"):
                    return pipe_res
                err_txt = str((pipe_res or {}).get("error") or "") if isinstance(pipe_res, dict) else ""
                if not _is_pipe_transport_error(err_txt):
                    return pipe_res
                _WIN_PIPE_FAILED_AT[pipe_key] = time.monotonic()
                try:
                    sys.stderr.write(f"[mydive] win CDP pipe fallback ({prefer_bin or 'auto'}): {err_txt}\n")
                except Exception:
                    pass
            except Exception as exc:
                if _is_pipe_transport_error(str(exc)):
                    _WIN_PIPE_FAILED_AT[pipe_key] = time.monotonic()
                    try:
                        sys.stderr.write(f"[mydive] win CDP pipe fallback ({prefer_bin or 'auto'}): {exc}\n")
                    except Exception:
                        pass
                else:
                    raise
    if action == "launch":
        return await asyncio.to_thread(launch_cdp_browser, int(port or 9222), url=str(args.get("url") or "about:blank"), prefer=prefer_bin)
    if action == "tabs":
        st = await cdp_status(port, browser="chromium")
        return {"ok": st["available"], "browser_kind": "chromium", "tabs": st["tabs"], "port": st["port"]}
    if action == "open":
        p = await _ensure_cdp_port(port, auto_launch=True, prefer_bin=prefer_bin)
        target_url = _norm_url(str(args.get("url") or "about:blank"))
        # If the CDP browser only has a single blank tab, navigate it directly instead of spawning a spare blank tab.
        try:
            existing_tabs = await asyncio.to_thread(_list_tabs_sync, p)
        except Exception:
            existing_tabs = []
        if (
            len(existing_tabs) == 1
            and str(existing_tabs[0].get("url") or "").strip().lower() in ("about:blank", "chrome://newtab/", "edge://newtab/")
            and existing_tabs[0].get("ws")
            and target_url != "about:blank"
        ):
            tab = existing_tabs[0]
            await _cdp_call(tab["ws"], "Page.navigate", {"url": target_url})
            cur_url, cur_title = await _wait_cdp_tab_ready(tab["ws"], target_url, tab["title"])
            return {"ok": True, "browser_kind": "chromium", "tab_id": tab["id"], "url": cur_url, "title": cur_title}
        q = urllib.parse.quote(target_url, safe=":/?&=%#+-_.")
        created = None
        for meth in ("PUT", "GET"):
            try:
                created = await asyncio.to_thread(_http_json, p, f"/json/new?{q}", method=meth, timeout=2.5)
                if isinstance(created, dict) and created.get("id"):
                    break
            except Exception:
                continue
        if not isinstance(created, dict) or not created.get("id"):
            _, info = await asyncio.to_thread(discover_cdp_port, p)
            bws = str(info.get("webSocketDebuggerUrl") or "")
            res = await _cdp_call(bws, "Target.createTarget", {"url": target_url})
            tid = str(res.get("targetId") or "")
            await asyncio.sleep(0.35)
            tabs = await asyncio.to_thread(_list_tabs_sync, p)
            tab = _pick_tab(tabs, tid)
            cur_url, cur_title = await _wait_cdp_tab_ready(tab.get("ws", ""), tab["url"], tab["title"])
            return {"ok": True, "browser_kind": "chromium", "tab_id": tab["id"], "url": cur_url, "title": cur_title}
        tab_ws = str(created.get("webSocketDebuggerUrl") or "")
        cur_url, cur_title = await _wait_cdp_tab_ready(
            tab_ws,
            str(created.get("url") or target_url),
            str(created.get("title") or ""),
        )
        return {
            "ok": True,
            "browser_kind": "chromium",
            "tab_id": str(created.get("id") or ""),
            "url": cur_url,
            "title": cur_title,
        }
    if action == "navigate":
        p = await _ensure_cdp_port(port, auto_launch=True, prefer_bin=prefer_bin)
        tabs = await asyncio.to_thread(_list_tabs_sync, p)
        if not tabs:
            return await browser_dispatch({**args, "action": "open", "browser": target})
        tab = _pick_tab(tabs, tab_id)
        target_url = _norm_url(str(args.get("url") or ""))
        await _cdp_call(tab["ws"], "Page.navigate", {"url": target_url})
        cur_url, cur_title = await _wait_cdp_tab_ready(tab["ws"], target_url, tab["title"])
        return {"ok": True, "browser_kind": "chromium", "tab_id": tab["id"], "url": cur_url, "title": cur_title}
    if action == "close":
        p = await _ensure_cdp_port(port, auto_launch=False)
        url_close = f"http://127.0.0.1:{p}/json/close/{urllib.parse.quote(str(tab_id or ''))}"
        await asyncio.to_thread(lambda: _NO_PROXY_OPENER.open(url_close, timeout=1.5).read())
        return {"ok": True, "browser_kind": "chromium", "closed": str(tab_id or "")}

    p = await _ensure_cdp_port(port, auto_launch=False)
    tabs = await asyncio.to_thread(_list_tabs_sync, p)
    tab = _pick_tab(tabs, tab_id)
    if action == "read":
        res = await _cdp_call(tab["ws"], "Runtime.evaluate", {"expression": _READ_JS, "returnByValue": True})
        raw = (res.get("result") or {}).get("value") or "{}"
        data = json.loads(raw) if isinstance(raw, str) else {}
        text = str(data.get("text") or "")
        max_chars = int(args.get("max_chars") or 3200)
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        return {
            "ok": True,
            "browser_kind": "chromium",
            "tab_id": tab["id"],
            "url": str(data.get("url") or tab["url"]),
            "title": str(data.get("title") or tab["title"]),
            "text": text,
            "elements": data.get("elements") or [],
            "challenge_widget": str(data.get("challenge_widget") or ""),
        }
    if action == "click":
        res = await _cdp_call(
            tab["ws"],
            "Runtime.evaluate",
            {"expression": _click_js(str(args.get("selector") or ""), str(args.get("text") or "")), "returnByValue": True},
        )
        return {"browser_kind": "chromium", **json.loads((res.get("result") or {}).get("value") or '{"ok":false}')}
    if action == "fill":
        res = await _cdp_call(
            tab["ws"],
            "Runtime.evaluate",
            {"expression": _fill_js(str(args.get("selector") or ""), str(args.get("text") or args.get("value") or ""), bool(args.get("submit", False))), "returnByValue": True},
        )
        return {"browser_kind": "chromium", **json.loads((res.get("result") or {}).get("value") or '{"ok":false}')}
    if action == "eval":
        res = await _cdp_call(
            tab["ws"],
            "Runtime.evaluate",
            {"expression": str(args.get("js") or args.get("expression") or ""), "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            return {"ok": False, "browser_kind": "chromium", "error": str(res["exceptionDetails"].get("text") or "JS error")}
        return {"ok": True, "browser_kind": "chromium", "value": (res.get("result") or {}).get("value")}
    return {"ok": False, "error": f"unknown browser action: {action}"}
