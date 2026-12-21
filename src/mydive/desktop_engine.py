"""Desktop and MCP-delegated tasks share one clean, model-driven route and checked action sink."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .act.mapping import Mapping
from .clock import ActionTiming
from .commands import GRID, NORM1000, Command, grid_to_frame, parse_line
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


class CheckedActions:
    """The caller holds Brain.acting() across the whole task, not just one batch."""

    allowed = {"move", "click", "double", "scroll", "press", "type", "open", "drag", "wait", "el_press", "el_type", "el_focus"}

    def __init__(self, brain: Brain):
        self.brain = brain
        self.batch = 0
        self.count = 0

    async def post(self, lines: list[str], frame: Frame, *, before_send=None, target=None, browser=None,
                   stop_after=None, space: str = NORM1000) -> None:
        b = self.brain
        if b.cfg.guide or b.cfg.dry_run:
            raise CommandFailure("当前模式只读。")
        if not isinstance(lines, list) or not 1 <= len(lines) <= 8:
            raise CommandFailure("每批需要 1 至 8 条指令。")
        commands = []
        for i, line in enumerate(lines, 1):
            if not isinstance(line, str) or len(line) > 8192 or len(line.splitlines()) != 1 or "\n" in line or "\r" in line:
                raise CommandFailure("指令格式错误。")
            if space == NORM1000:
                cmd = parse_line(line, width=GRID + 1, height=GRID + 1, index=i, elements=b.table)
                if isinstance(cmd, Command):
                    cmd = grid_to_frame(cmd, frame.width, frame.height)
            else:
                cmd = parse_line(line, width=frame.width, height=frame.height, index=i, elements=b.table)
            if not isinstance(cmd, Command) or cmd.verb not in self.allowed:
                raise CommandFailure("指令无效或不适合当前模式。")
            if browser is not None:
                if len(lines) != 1 or cmd.verb != "open":
                    raise CommandFailure("浏览器访问只接受单个网址。")
                cmd.args["browser"] = browser
            if b.refuses(cmd):
                raise CommandFailure("指令无效或不适合当前模式。")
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
            now = b.clock.now()
            timing = ActionTiming(self.batch, cmd.index, cmd.raw, latest.t, now, now, now, now)
            b.print(f"执行：{cmd.raw}")
            await b._dispatch(cmd, timing, latest, before_send=before_send, local_target=target)
            if b._stopping() or timing.extra.get("verdict") not in ("allow", "confirm") or timing.extra.get("error"):
                err = timing.extra.get("error")
                raise CommandFailure(f"{cmd.verb} 未完成：{err}" if err else f"{cmd.verb} 未完成，已停止后续操作。")
            self.count += 1
            b._log("desktop_action", batch=self.batch, verb=cmd.verb, dispatch_ms=timing.clocks()["dispatch"])
            if stop_after and stop_after(cmd, timing):
                break
            if cmd.verb == "open" and idx < len(commands) - 1:
                await asyncio.sleep(0.20)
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
