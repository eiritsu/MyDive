"""Resolve known GUI apps without a shell or searching the working directory."""

from __future__ import annotations

import ntpath
import os


SYSTEM = {
    "calculator": r"System32\calc.exe", "计算器": r"System32\calc.exe",
    "notepad": r"System32\notepad.exe", "记事本": r"System32\notepad.exe",
    "explorer": "explorer.exe", "文件资源管理器": "explorer.exe",
}
APPS = {
    "wechat": ("Weixin.exe", "WeChat.exe"), "weixin": ("Weixin.exe", "WeChat.exe"), "微信": ("Weixin.exe", "WeChat.exe"),
    "dingtalk": ("DingTalk.exe",), "钉钉": ("DingTalk.exe",),
    "lark": ("Feishu.exe", "Lark.exe"), "feishu": ("Feishu.exe", "Lark.exe"), "飞书": ("Feishu.exe", "Lark.exe"),
    "浏览器": ("msedge.exe", "chrome.exe"),
    "google chrome": ("chrome.exe",), "chrome": ("chrome.exe",),
    "microsoft edge": ("msedge.exe",), "edge": ("msedge.exe",),
    "qq": ("QQ.exe",), "firefox": ("firefox.exe",),
}
LOCATIONS = {
    "firefox.exe": r"Mozilla Firefox\firefox.exe",
    "Weixin.exe": r"Tencent\Weixin\Weixin.exe",
    "WeChat.exe": r"Tencent\WeChat\WeChat.exe",
    "chrome.exe": r"Google\Chrome\Application\chrome.exe",
    "msedge.exe": r"Microsoft\Edge\Application\msedge.exe",
    "Feishu.exe": r"Feishu\Feishu.exe",
}


def registered(exe: str) -> str | None:
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                path = os.path.expandvars(winreg.QueryValueEx(key, None)[0].strip('"'))
                if ntpath.isabs(path) and ntpath.basename(path).casefold() == exe.casefold() and os.path.isfile(path):
                    return path
        except OSError:
            continue
    return None


def _norm_key(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def list_start_menu_apps() -> list[tuple[str, str]]:
    """Return [(display_name, lnk_path)] from Windows Start Menu Programs."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    roots = [
        ntpath.join(os.environ.get("ProgramData", ""), r"Microsoft\Windows\Start Menu\Programs"),
        ntpath.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
    ]
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.casefold().endswith(".lnk"):
                    continue
                stem = fn[:-4]
                if any(bad in stem.casefold() for bad in ("uninstall", "卸载", "help", "帮助", "readme")):
                    continue
                key = _norm_key(stem)
                if key and key not in seen:
                    seen.add(key)
                    out.append((stem, ntpath.join(dirpath, fn)))
    return out


_WIN_TEXT_ALIASES: dict[str, tuple[str, ...]] = {
    "wechat": ("微信", "wechat", "weixin"),
    "weixin": ("微信", "wechat", "weixin"),
    "微信": ("微信", "wechat", "weixin"),
    "feishu": ("飞书", "feishu", "lark"),
    "lark": ("飞书", "feishu", "lark"),
    "飞书": ("飞书", "feishu", "lark"),
    "dingtalk": ("钉钉", "dingtalk"),
    "钉钉": ("钉钉", "dingtalk"),
    "microsoftedge": ("edge", "微软浏览器", "msedge"),
    "googlechrome": ("chrome", "谷歌浏览器"),
    "firefox": ("firefox", "火狐"),
    "qq": ("qq",),
}


def match_installed_apps_for_text(text: str) -> list[str]:
    norm_text = _norm_key(text)
    raw_low = str(text or "").lower()
    if not norm_text:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for stem, _ in list_start_menu_apps():
        sk = _norm_key(stem)
        matched = len(sk) >= 2 and sk in norm_text
        if not matched and sk in _WIN_TEXT_ALIASES:
            matched = any(alias in raw_low or alias in norm_text for alias in _WIN_TEXT_ALIASES[sk])
        if matched and sk not in seen:
            seen.add(sk)
            hits.append(stem)
    # Fallback to well-known installed Windows APPS (e.g. Weixin.exe / Feishu.exe / msedge.exe)
    # when Start Menu shortcut uses a localized or different display name.
    if not hits:
        for app_key in ("wechat", "lark", "dingtalk", "edge", "chrome", "firefox", "qq"):
            aliases = _WIN_TEXT_ALIASES.get(app_key, (app_key,))
            if any(a in raw_low or a in norm_text for a in aliases):
                try:
                    resolved = resolve_app(app_key)
                    if resolved and os.path.isfile(resolved):
                        stem = os.path.splitext(ntpath.basename(resolved))[0]
                        if stem.lower() not in seen:
                            seen.add(stem.lower())
                            hits.append(stem)
                except Exception:
                    pass
    return hits[:6]


def resolve_app(target: str) -> str:
    name = target.casefold()
    if name in SYSTEM:
        return ntpath.join(os.environ["SystemRoot"], SYSTEM[name])
    if name in APPS:
        for exe in APPS[name]:
            if path := registered(exe):
                return path
            if exe in LOCATIONS:
                for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
                    root = os.environ.get(key)
                    if root and os.path.isfile(path := ntpath.join(root, LOCATIONS[exe])):
                        return path
    key = _norm_key(target)
    if key:
        shortcuts = list_start_menu_apps()
        for stem, lnk in shortcuts:
            if _norm_key(stem) == key:
                return lnk
        for stem, lnk in shortcuts:
            sk = _norm_key(stem)
            if len(key) >= 3 and (key in sk or sk in key):
                return lnk
    if name in APPS:
        raise FileNotFoundError("未找到已安装的目标应用，请先手动打开。")
    return target  # Existing URL, path or an application known to ShellExecute.
