"""Zero-LLM fast-path for unambiguous atomic desktop commands (~80-150 ms)."""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass

from .act.executor import _find_macos_app
from .platforms import local_platform

APP_ALIASES = {
    "微信": "WeChat",
    "访达": "Finder",
    "浏览器": "Safari",
    "终端": "Terminal",
    "备忘录": "Notes",
    "日历": "Calendar",
    "邮件": "Mail",
    "钉钉": "DingTalk",
    "飞书": "Lark",
    "计算器": "Calculator",
    "系统设置": "System Settings",
    "设置": "System Settings",
}

_POLITE_PREFIX = re.compile(
    r"^(?:请|麻烦|帮我|给我|帮忙|能不能|可以|please\s+|could you\s+|can you\s+)+",
    re.I,
)
_TRAILING = re.compile(r"[。！？!?.,，；;\s]+$")
_TRAILING_FILLER = re.compile(r"(?:一下|吧|呗|呀|啊|哦)$")
_MULTI_STEP_HINT = re.compile(
    r"(?:然后|并且|接着|再去|搜索|查一下|查询|发给|发送|回复|下载|登录|购买|支付|删除|http://|https://|[，,；;\n])",
    re.I,
)

_AGAIN_RE = re.compile(
    r"^(?:再来一次|再来一下|继续|再多一点|再滚一点|多一点|再往下一点|再往上一点|again|once more|more|keep going|a little more|a bit more)$",
    re.I,
)
_LITTLE_RE = re.compile(r"(?:一点|little|bit)", re.I)
_OPEN_RE = re.compile(r"^(?:打开|启动|切到|切换到|open|launch)\s*(.+)$", re.I)
_TYPE_RE = re.compile(r"^(?:输入|打字|键入|type|write)\s*[:：]?\s+(.+)$", re.I)
_NOT_DICTATION = re.compile(r"^(?:an?|the|my|me|some|up|down|out|about)\b", re.I)


@dataclass(frozen=True)
class FastCommand:
    lines: list[str]
    summary: str
    repeatable: bool = False
    kind: str = "shortcut"
    scroll_dy: int = 0


_LAST_REPEAT: tuple[float, FastCommand] | None = None
_REPEAT_WINDOW_S = 15.0


def _clean(text: str) -> str:
    s = (text or "").strip()
    s = _TRAILING.sub("", s)
    s = _POLITE_PREFIX.sub("", s).strip()
    s = _TRAILING.sub("", s)
    s = _TRAILING_FILLER.sub("", s).strip()
    return s


def _resolve_installed_app(raw: str) -> str | None:
    name = raw.strip().strip("\"'《》「」")
    if not name or len(name) > 40 or any(ch in name for ch in "/\\:"):
        return None
    if re.search(r"(?:网页|网站|链接|文件|目录|里面|里|中的|的)", name):
        return None
    alias = APP_ALIASES.get(name, name)
    if sys.platform == "darwin":
        hit = _find_macos_app(alias) or _find_macos_app(name)
        if hit:
            return os.path.basename(hit)[:-4] if hit.endswith(".app") else alias
        return None
    if sys.platform == "win32":
        from .act.win_apps import list_installed_windows_apps, _norm_key

        key = _norm_key(alias)
        if not key:
            return None
        for label, _path in list_installed_windows_apps():
            if _norm_key(label) == key:
                return label
        return None
    return None


def match_fastpath(text: str, *, cx: int = 640, cy: int = 360) -> FastCommand | None:
    """Return a zero-ambiguity atomic command, or None to hand off to the LLM."""
    global _LAST_REPEAT
    raw = (text or "").strip()
    if not raw or len(raw) > 48:
        return None

    said = _clean(raw)
    if not said:
        return None

    # 1. Repeat last repeatable shortcut/scroll within 15 seconds
    if _AGAIN_RE.match(said) and _LAST_REPEAT is not None:
        ts, prev = _LAST_REPEAT
        if time.monotonic() - ts <= _REPEAT_WINDOW_S and prev.repeatable:
            if prev.scroll_dy and _LITTLE_RE.search(said):
                dy = int(prev.scroll_dy / 2) or (1 if prev.scroll_dy > 0 else -1)
                return FastCommand(
                    [f"scroll {cx} {cy} 0 {dy}"],
                    "已再微调滚动一点。",
                    repeatable=True,
                    kind="scroll",
                    scroll_dy=dy,
                )
            return prev

    # 2. Direct dictation ("输入 xxx" / "type xxx")
    m_type = _TYPE_RE.match(raw.strip())
    if m_type:
        body = m_type.group(1).strip()
        if body and not _NOT_DICTATION.match(body) and "\n" not in body:
            escaped = body.replace("\\", "\\\\").replace('"', '\\"')
            return FastCommand([f'type "{escaped}"'], f"已输入：{body[:40]}", kind="type")

    # Reject any multi-step / compound prompt immediately
    if _MULTI_STEP_HINT.search(said):
        return None

    plat = local_platform()
    mod = "cmd" if plat == "macos" else "ctrl"
    back = "cmd+[" if plat == "macos" else "alt+left"
    fwd = "cmd+]" if plat == "macos" else "alt+right"

    shortcuts: list[tuple[str, list[str], str, bool, int]] = [
        (r"往下滚|向下滚|向下滚动|往下翻|scroll down", [f"scroll {cx} {cy} 0 5"], "已向下滚动。", True, 5),
        (r"往上滚|向上滚|向上滚动|往上翻|scroll up", [f"scroll {cx} {cy} 0 -5"], "已向上滚动。", True, -5),
        (r"放大|页面放大|放大页面|make it bigger|zoom in", [f"press {mod}+="], "已放大视图。", True, 0),
        (r"缩小|页面缩小|缩小页面|make it smaller|zoom out", [f"press {mod}+-"], "已缩小视图。", True, 0),
        (r"重置缩放|恢复默认大小|reset zoom", [f"press {mod}+0"], "已重置缩放。", False, 0),
        (r"新建标签页|新标签页|开个新标签|new tab", [f"press {mod}+t"], "已新建标签页。", False, 0),
        (r"关闭标签页|关掉标签页|关闭当前标签|close tab|close the tab", [f"press {mod}+w"], "已关闭当前标签页。", False, 0),
        (r"下一个标签页|切换标签页|next tab", ["press ctrl+tab"], "已切换到下一个标签页。", True, 0),
        (r"上一个标签页|previous tab|prev tab", ["press ctrl+shift+tab"], "已切换到上一个标签页。", True, 0),
        (r"后退|返回上一页|上一页|go back", [f"press {back}"], "已返回上一页。", False, 0),
        (r"前进|下一页|go forward", [f"press {fwd}"], "已前进到下一页。", False, 0),
        (r"刷新|刷新页面|reload|refresh", [f"press {mod}+r"], "已刷新页面。", False, 0),
        (r"地址栏|聚焦地址栏|address bar", [f"press {mod}+l"], "已定位到地址栏。", False, 0),
        (r"页内查找|页面查找|查找|find|search this page", [f"press {mod}+f"], "已打开页内查找。", False, 0),
        (r"复制|copy", [f"press {mod}+c"], "已复制。", False, 0),
        (r"粘贴|paste", [f"press {mod}+v"], "已粘贴。", False, 0),
        (r"撤销|undo", [f"press {mod}+z"], "已撤销。", False, 0),
        (r"保存|save", [f"press {mod}+s"], "已保存。", False, 0),
        (r"全选|select all", [f"press {mod}+a"], "已全选。", False, 0),
        (r"回车|按回车|确认回车|press enter|press return", ["press return"], "已按下回车。", False, 0),
        (r"调大音量|音量加|大声点|volume up|louder", ["press volumeup"], "已调大音量。", True, 0),
        (r"调小音量|音量减|小声点|volume down|quieter", ["press volumedown"], "已调小音量。", True, 0),
        (r"静音|取消静音|mute|unmute", ["press mute"], "已切换静音状态。", False, 0),
    ]

    for pat, lines, summary, repeatable, sdy in shortcuts:
        if re.fullmatch(pat, said, re.I):
            cmd = FastCommand(lines, summary, repeatable=repeatable, kind="scroll" if sdy else "shortcut", scroll_dy=sdy)
            if repeatable:
                _LAST_REPEAT = (time.monotonic(), cmd)
            return cmd

    # 3. Direct installed app launch ("打开 计算器" / "open Safari")
    m_open = _OPEN_RE.match(said)
    if m_open:
        app_target = _resolve_installed_app(m_open.group(1))
        if app_target:
            escaped = app_target.replace("\\", "\\\\").replace('"', '\\"')
            return FastCommand([f'open "{escaped}"'], f"已打开 {app_target}。", kind="open")

    return None
