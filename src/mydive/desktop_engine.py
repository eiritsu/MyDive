"""Desktop and MCP-delegated tasks share one clean, model-driven route and checked action sink."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .act.mapping import Mapping
from .clock import ActionTiming
from .commands import GRID, NORM1000, Command, grid_to_frame, parse_line, split_glued_commands
from .config import split_spec
from .types import Frame

if TYPE_CHECKING:
    from .brain import Brain, RunResult


@dataclass(frozen=True)
class Route:
    kind: str
    plan_first: bool = False


def select_route(text: str, spec: str, mode: str) -> Route:
    """Always let the selected model plan and act—no hardcoded app/search regex hijacks."""
    if split_spec(spec)[0] in {"openai-realtime", "realtime", "gemini-live"}:
        return Route("realtime")
    return Route("planner")


class CommandFailure(RuntimeError):
    """A rejected or failed batch is terminal: never replay a partial action."""


class UserYieldedError(RuntimeError):
    """Recoverable pause triggered by UserYieldGate when the user intervenes."""


class InvalidCommandError(CommandFailure):
    """Recoverable syntax/range error in a model-generated command line."""

    def __init__(self, line: str, reason: str):
        self.line = line
        self.reason = reason
        super().__init__(f"invalid command {line!r}: {reason}")


class FocusDriftError(RuntimeError):
    """Recoverable delivery guard: foreground app drifted before an input command landed."""

    def __init__(self, expected: str, actual: str, verb: str):
        self.expected = expected
        self.actual = actual
        self.verb = verb
        super().__init__(f"foreground app drifted from {expected!r} to {actual!r} before {verb}")


class TargetNotFoundError(RuntimeError):
    """Recoverable grounding miss: `click "text"` did not match visible text in the frontmost window."""

    def __init__(self, query: str, candidates: list[str]):
        self.query = query
        self.candidates = candidates
        super().__init__(f"visible text {query!r} not found in frontmost window")


def _norm_owner_key(name: str | None) -> str:
    s = "".join(ch for ch in str(name or "").lower() if ch.isalnum())
    if s.endswith("exe") and len(s) > 3:
        s = s[:-3]
    aliases = {
        "微信": "wechat",
        "weixin": "wechat",
        "飞书": "lark",
        "feishu": "lark",
        "钉钉": "dingtalk",
        "访达": "finder",
        "终端": "terminal",
        "备忘录": "notes",
        "邮件": "mail",
        "msedge": "microsoftedge",
        "edge": "microsoftedge",
        "chrome": "googlechrome",
    }
    return aliases.get(s, s)


def is_quit_shortcut(cmd: Command, task_text: str = "") -> bool:
    """Block accidental process-termination shortcuts (Cmd+Q / Alt+F4) unless task asks to quit."""
    if cmd.verb != "press":
        return False
    keys = {str(k).lower() for k in (cmd.args.get("keys") or [])}
    is_quit = (
        ({"cmd", "q"}.issubset(keys) and len(keys) == 2)
        or ({"alt", "f4"}.issubset(keys) and len(keys) == 2)
        or ({"option", "f4"}.issubset(keys) and len(keys) == 2)
    )
    if not is_quit:
        return False
    low = str(task_text or "").lower()
    allow_words = ("退出", "关闭应用", "关闭软件", "关闭程序", "关掉", "quit ", "exit ", "close app", "kill ")
    return not any(w in low for w in allow_words)


class CheckedActions:
    """The caller holds Brain.acting() across the whole task, not just one batch."""

    allowed = {
        "move",
        "click",
        "click_text",
        "double",
        "scroll",
        "press",
        "type",
        "open",
        "drag",
        "wait",
        "el_press",
        "el_type",
        "el_focus",
    }

    def __init__(self, brain: Brain):
        self.brain = brain
        self.batch = 0
        self.count = 0
        self.locked_app: str | None = None
        self.last_pointer_px: tuple[int, int] | None = None
        self.last_pointer_action: str = ""
        self.last_resolved_target: str | None = None
        self.last_target_in_header: bool = False
        self.last_clamped_note: str | None = None
        self.last_coord_note: str | None = None
        self.last_scroll_dy: int = 0
        self.last_batch_verbs: list[str] = []

    def _matches_locked_app(self, actual: str | None) -> bool:
        if not self.locked_app or not actual:
            return True
        a = _norm_owner_key(actual)
        e = _norm_owner_key(self.locked_app)
        if not a or not e:
            return True
        return a == e or a in e or e in a

    async def post(
        self,
        lines: list[str],
        frame: Frame,
        *,
        before_send=None,
        target=None,
        browser=None,
        stop_after=None,
        space: str = NORM1000,
        ocr_lines: list[str] | None = None,
    ) -> None:
        from .local_vision import find_text_target, frontmost_window_info

        b = self.brain
        self.last_resolved_target = None
        self.last_target_in_header = False
        self.last_clamped_note = None
        self.last_coord_note = None
        self.last_scroll_dy = 0
        self.last_batch_verbs = []
        if b.cfg.guide or b.cfg.dry_run:
            raise CommandFailure("当前模式只读。")
        if not isinstance(lines, list) or not lines:
            raise CommandFailure("每批至少需要 1 条指令。")
        expanded: list[str] = []
        w_chk = GRID + 1 if space == NORM1000 else frame.width
        h_chk = GRID + 1 if space == NORM1000 else frame.height
        for raw_line in lines[:8]:
            if not isinstance(raw_line, str) or len(raw_line) > 8192:
                raise InvalidCommandError(str(raw_line)[:120], "single-line command required")
            for sub in raw_line.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                sub_s = sub.strip()
                if not sub_s:
                    continue
                expanded.extend(split_glued_commands(sub_s, width=w_chk, height=h_chk, elements=b.table))
        lines = expanded[:8]
        if not lines:
            raise CommandFailure("每批至少需要 1 条指令。")
        commands = []
        for i, line in enumerate(lines, 1):
            if space == NORM1000:
                cmd = parse_line(line, width=GRID + 1, height=GRID + 1, index=i, elements=b.table)
                if isinstance(cmd, Command):
                    cmd = grid_to_frame(cmd, frame.width, frame.height)
                else:
                    # Recover gracefully when a model echoes screenshot pixel coordinates (>1000)
                    # from an external MCP caller or observe response instead of 0-1000 grid coords.
                    px_cmd = parse_line(line, width=frame.width, height=frame.height, index=i, elements=b.table)
                    if isinstance(px_cmd, Command) and px_cmd.verb in ("click", "double", "move", "scroll", "drag"):
                        cmd = px_cmd
                        self.last_coord_note = (
                            f"Auto-interpreted out-of-grid coordinates in {line!r} as screenshot pixels "
                            f"({frame.width}x{frame.height}); prefer 0-1000 normalized grid in future calls."
                        )
            else:
                cmd = parse_line(line, width=frame.width, height=frame.height, index=i, elements=b.table)
            if not isinstance(cmd, Command) or cmd.verb not in self.allowed:
                reason = getattr(cmd, "reason", None) or "unsupported or malformed command"
                raise InvalidCommandError(line, str(reason))
            if browser is not None:
                if len(lines) != 1 or cmd.verb != "open":
                    raise CommandFailure("浏览器访问只接受单个网址。")
                cmd.args["browser"] = browser
            if b.refuses(cmd):
                raise CommandFailure("指令无效或不适合当前模式。")
            if is_quit_shortcut(cmd, getattr(b, "task", "")):
                raise CommandFailure("已拦截未授权的退出应用快捷键（Cmd+Q / Alt+F4），避免误关正在运行的应用。")
            if cmd.verb == "wait" and cmd.args["ms"] > 5000:
                cmd.args["ms"] = 5000
            if cmd.verb == "scroll":
                for axis in ("dx", "dy"):
                    val = int(cmd.args.get(axis, 0))
                    if abs(val) > 30:
                        val = int(round(val / 40.0)) or (1 if val > 0 else -1)
                    cmd.args[axis] = max(-15, min(15, val))
            commands.append(cmd)
        self.batch += 1
        for idx, cmd in enumerate(commands):
            latest = b.ring.newest()
            if b._stopping() or latest is None:
                raise CommandFailure("桌面操作已停止。")
            if Mapping.for_frame(latest) != Mapping.for_frame(frame):
                raise CommandFailure("显示区域已变化，请重新定位。")
            # SkyDive-style PointerDeliveryMonitor: verify foreground window lock before every input command
            win_info = frontmost_window_info(latest)
            actual_owner = (win_info or {}).get("owner") or b.frontmost_app()
            if cmd.verb == "open":
                pass
            elif cmd.verb != "wait":
                if self.locked_app and actual_owner and not self._matches_locked_app(actual_owner):
                    b.executor.release_all()
                    b.print(f"已拦截焦点漂移：{self.locked_app} -> {actual_owner}，停止投递 {cmd.verb}")
                    raise FocusDriftError(self.locked_app, actual_owner, cmd.verb)
                if not self.locked_app and actual_owner:
                    self.locked_app = actual_owner
            # Universal semantic click_text grounding inside frontmost window
            if cmd.verb == "click_text":
                win_px = (win_info or {}).get("bounds_px")
                found = await asyncio.to_thread(
                    find_text_target,
                    latest,
                    str(cmd.args.get("text") or ""),
                    elements=b.table,
                    ocr_lines=ocr_lines if idx == 0 else None,
                    space=space,
                    win_bounds_px=win_px,
                )
                if not found.get("ok"):
                    b.executor.release_all()
                    raise TargetNotFoundError(str(cmd.args.get("text") or ""), list(found.get("candidates") or []))
                tx, ty = int(found["x_px"]), int(found["y_px"])
                matched = str(found.get("matched") or cmd.args.get("text") or "")
                src = str(found.get("source") or "ocr")
                self.last_resolved_target = f'"{matched}" ({src})'
                self.last_target_in_header = bool(found.get("in_header"))
                cnt = int(cmd.args.get("count") or 1)
                btn = str(cmd.args.get("button") or "left")
                raw_desc = f'click {tx} {ty}  # "{matched}"'
                if cnt == 2 and btn == "left":
                    cmd = Command("double", {"x": tx, "y": ty}, raw_desc, cmd.index, source=cmd.as_written)
                else:
                    cmd = Command("click", {"x": tx, "y": ty, "button": btn, "count": cnt}, raw_desc, cmd.index, source=cmd.as_written)
            # Universal window-bounds clamp + SkyDive-style ~55% viewport half-screen scroll cap
            if cmd.verb == "scroll" and win_info is not None:
                wx1, wy1, wx2, wy2 = win_info["bounds_px"]
                ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
                sx, sy = int(cmd.args["x"]), int(cmd.args["y"])
                mx = min(40, max(12, ww // 12))
                my = min(48, max(16, wh // 12))
                if sx < wx1 + 6 or sx > wx2 - 6 or sy < wy1 + 6 or sy > wy2 - 6:
                    nx = max(wx1 + mx, min(wx2 - mx, sx))
                    ny = max(wy1 + my, min(wy2 - my, sy))
                    cmd.args["x"], cmd.args["y"] = nx, ny
                    self.last_clamped_note = (
                        f"Adjusted out-of-window scroll ({sx},{sy}) -> ({nx},{ny}) px "
                        f"to stay inside frontmost window [{wx1},{wy1},{wx2},{wy2}] px."
                    )
                # Adaptive half-viewport cap: ensure one scroll moves ~50-55% of content height
                # so adjacent frames always retain ~45% overlap regardless of window size.
                import sys as _sys

                bpt = win_info.get("bounds_pt")
                if bpt is not None:
                    win_h_pt = max(120.0, float(bpt[3]) - float(bpt[1]))
                    unit_pt = 52.0 if _sys.platform == "win32" else 38.0
                    # Estimate scrollable pane ~72% of window height; target <= 52% of pane height
                    max_lines = max(4, min(9, int(round((win_h_pt * 0.72 * 0.52) / unit_pt))))
                    raw_dy = int(cmd.args.get("dy", 0))
                    if abs(raw_dy) > max_lines:
                        cmd.args["dy"] = max_lines if raw_dy > 0 else -max_lines
                self.last_scroll_dy = int(cmd.args.get("dy", 0))
            now = b.clock.now()
            timing = ActionTiming(self.batch, cmd.index, cmd.raw, latest.t, now, now, now, now)
            b.print(f"执行：{cmd.raw}")
            await b._dispatch(cmd, timing, latest, before_send=before_send, local_target=target)
            if timing.extra.get("user_yielded") and not b._stopping():
                b.executor.release_all()
                raise UserYieldedError("用户正在操作，已暂时让位。")
            if b._stopping() or timing.extra.get("verdict") not in ("allow", "confirm") or timing.extra.get("error"):
                b.executor.release_all()
                err = timing.extra.get("error")
                raise CommandFailure(f"{cmd.verb} 未完成：{err}" if err else f"{cmd.verb} 未完成，已停止后续操作。")
            self.count += 1
            self.last_batch_verbs.append(cmd.verb)
            if cmd.verb in ("click", "double", "move", "scroll") and "x" in cmd.args and "y" in cmd.args:
                self.last_pointer_px = (int(cmd.args["x"]), int(cmd.args["y"]))
                self.last_pointer_action = cmd.verb
            elif cmd.verb == "drag" and "x2" in cmd.args and "y2" in cmd.args:
                self.last_pointer_px = (int(cmd.args["x2"]), int(cmd.args["y2"]))
                self.last_pointer_action = "drag"
            elif cmd.verb in ("el_press", "el_type", "el_focus"):
                el = cmd.args.get("element")
                if isinstance(el, dict):
                    self.last_pointer_px = (int(el["x"] + el["w"] // 2), int(el["y"] + el["h"] // 2))
                    self.last_pointer_action = "click"
            elif cmd.verb == "open":
                self.last_pointer_px = None
                self.last_pointer_action = ""
                # Refresh window lock to the newly activated app; poll briefly so OS focus switch completes
                # before the next command (e.g. `press ctrl+l`) is checked by the focus-drift guard.
                open_target = str(cmd.args.get("text") or "").strip()
                target_key = _norm_owner_key(open_target)
                is_url = open_target.startswith(("http://", "https://", "mailto:"))
                matched_owner = None
                for _ in range(15):
                    await asyncio.sleep(0.10)
                    cand = b.frontmost_app()
                    if cand:
                        ck = _norm_owner_key(cand)
                        if is_url or not target_key or ck == target_key or target_key in ck or ck in target_key:
                            matched_owner = cand
                            break
                self.locked_app = matched_owner or open_target or None
            b._log("desktop_action", batch=self.batch, verb=cmd.verb, dispatch_ms=timing.clocks()["dispatch"])
            if stop_after and stop_after(cmd, timing):
                break
            if cmd.verb == "open" and idx < len(commands) - 1:
                await asyncio.sleep(0.22)
            elif cmd.verb in ("click", "double") and idx < len(commands) - 1:
                nxt_verb = commands[idx + 1].verb
                if nxt_verb in ("type", "press"):
                    # Let search boxes / dialogs finish focusing before typing or pressing Enter
                    await asyncio.sleep(0.16)
            elif cmd.verb == "type" and idx < len(commands) - 1 and commands[idx + 1].verb == "press":
                # Let autocomplete / search results populate before pressing Return
                await asyncio.sleep(0.18)
        capturer = getattr(b, "capturer", None)
        if capturer is not None and hasattr(capturer, "trigger_now"):
            capturer.trigger_now()


async def run_desktop(brain: Brain, text: str, route: Route, backend=None, context: str = "") -> RunResult:
    from .brain import RunResult

    if route.kind == "planner":
        return await brain.run(text)
    brain.task = text
    actions = CheckedActions(brain)
    try:
        with brain.acting():
            try:
                async with asyncio.timeout(max(300.0, brain.cfg.max_seconds)):
                    frame = await brain.ring.wait_first(timeout=5.0)
                    if frame is None or brain._stopping():
                        raise CommandFailure("屏幕采集已中断，请检查录屏权限。")
                    frame = brain.ring.newest() or frame
                    from .live.desktop import DesktopSession

                    session = DesktopSession(backend, actions, plan_first=route.plan_first)
                    result = await session.run(text, frame, context)
            finally:
                await brain._let_go_bounded("desktop task ended")
    except TimeoutError:
        result = RunResult("timeout", error="任务已超时，已停止后续操作。")
    except CommandFailure as exc:
        result = RunResult("stopped", error=str(exc))
    result.commands = actions.count
    result.turns = actions.batch
    result.timings = brain.timings
    brain._log("run_done", status=result.status, turns=result.turns, commands=result.commands, route=route.kind)
    return result
