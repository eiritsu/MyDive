"""Lightweight task working memory, AX tree diffing, and visible-outcome completion gate."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..local_vision import ViewportLedger

_SHALLOW_COMPLETION_RE = re.compile(
    r"^(已打开|已启动|已切换到?|已进入|已滚动|已查看|已搜索|已完成|已导航|已访问|done\b|opened\b|scrolled\b|searched\b)",
    re.I,
)
_READ_GOAL_RE = re.compile(
    r"(查看|看看|看一下|看下|读|总结|汇总|整理|归纳|分析|对比|核对|补查|查一下|查下|查询|搜索|搜一下|搜下|"
    r"聊天记录|最新消息|未读|邮件|日程|待办|详情|内容|原文|逐条|"
    r"check|read|view|summarize|summary|compare|analyze|search|look\s+up|find\s+out)",
    re.I,
)


def compute_ax_diff(prev_lines: list[str] | None, cur_lines: list[str] | None) -> tuple[list[str], bool]:
    """Return a compact diff of accessibility lines when most elements stayed unchanged.

    Inspired by `@oai/cua` AX Tree Diff: cuts token overhead on repeated turns in the same
    window while still falling back to the full list whenever >= 55% of elements changed.
    Returns `(lines_to_show, is_diff)`.
    """
    cur = list(cur_lines or [])
    if not prev_lines or not cur:
        return cur, False
    prev_set = set(prev_lines)
    cur_set = set(cur)
    added = [l for l in cur if l not in prev_set]
    removed_count = sum(1 for l in prev_lines if l not in cur_set)
    # If screen barely changed, return compact diff; if view switched significantly, return full list.
    if not added and removed_count == 0:
        return [f"(unchanged: {len(cur)} elements)"], True
    if len(added) + removed_count < max(6, int(len(cur) * 0.45)):
        out = [f"(AX diff: +{len(added)} / -{removed_count}, {len(cur)} total)"]
        out.extend(added[:40])
        return out, True
    return cur, False


@dataclass
class TaskState:
    """Compact live working memory shared across Realtime, Planner, and MCP."""

    goal: str = ""
    needs_report: bool = False
    notes: list[tuple[str, str]] = field(default_factory=list)
    todo_items: list[str] = field(default_factory=list)
    visited_views: list[str] = field(default_factory=list)
    scan_scroll_used: bool = False
    completion_rejections: int = 0
    _prev_ax_lines: list[str] | None = field(default=None, repr=False)

    @classmethod
    def for_task(cls, goal: str, *, needs_report: bool | None = None) -> "TaskState":
        raw = " ".join(str(goal or "").split())
        inferred_report = bool(_READ_GOAL_RE.search(raw)) if needs_report is None else bool(needs_report)
        return cls(goal=raw, needs_report=inferred_report)

    def add_todos(self, items: list[str]) -> None:
        for raw_t in items[:24]:
            ts = str(raw_t or "").strip()[:60]
            if ts and ts not in self.todo_items:
                self.todo_items.append(ts)

    def record_note(self, item: str, finding: str) -> None:
        key = str(item or "").strip()[:80]
        val = str(finding or "").strip()[:600]
        if not key or not val:
            return
        existing = next((v for k, v in self.notes if k == key), "")
        if existing and val not in existing and existing not in val:
            merged = f"{existing} | {val}"[:1100]
        elif existing and val in existing:
            merged = existing
        else:
            merged = val
        self.notes = [(k, v) for k, v in self.notes if k != key]
        self.notes.append((key, merged))

    def mark_view(self, label: str) -> None:
        clean = " ".join(str(label or "").split())[:60]
        if clean and clean not in self.visited_views:
            self.visited_views.append(clean)
            del self.visited_views[:-24]

    def scratchpad_fields(self) -> dict:
        out: dict = {}
        checked = [item for item, _ in self.notes]
        if checked:
            out["checked_items"] = checked[-16:]
        if self.todo_items:
            checked_low = [c.lower() for c in checked]
            rem = [
                t
                for t in self.todo_items
                if not any(t.lower() in cl or cl in t.lower() for cl in checked_low)
            ]
            out["remaining_items"] = rem[:16]
        return out

    def format_ax_lines(self, cur_ax_lines: list[str], *, force_full: bool = False) -> tuple[list[str], bool]:
        if force_full:
            self._prev_ax_lines = list(cur_ax_lines)
            return list(cur_ax_lines), False
        out, is_diff = compute_ax_diff(self._prev_ax_lines, cur_ax_lines)
        self._prev_ax_lines = list(cur_ax_lines)
        return out, is_diff

    def render_checkpoint(self, *, actions_done: int = 0, tool_calls: int = 0) -> str:
        """Compact SkyDive-style progress notes for context compaction rollover."""
        lines = [
            f"[Task Checkpoint] Goal: {self.goal[:180]}",
            f"Progress: {actions_done} actions across {tool_calls} tool calls.",
        ]
        if self.notes:
            lines.append("Recorded findings (do NOT re-read these items):")
            for k, v in self.notes[-24:]:
                lines.append(f"- {k}: {v}")
        rem = self.scratchpad_fields().get("remaining_items") or []
        if rem:
            lines.append("Remaining items: " + ", ".join(rem[:12]))
        lines.append("Continue seamlessly toward the remaining part of the user's goal.")
        return "\n".join(lines)

    def check_completion_gate(
        self,
        status: str,
        summary: str,
        *,
        ledger: "ViewportLedger | None" = None,
    ) -> str | None:
        """Visible-outcome completion gate (inspired by cua-repl task-completion.md).

        Returns a short rejection message if the model attempts to finish a read/inspect
        task with a shallow action-only reply (e.g. '已打开微信'); returns None when acceptable.
        Allows at most 1 rejection per task so a model can never get stuck in a gate loop.
        """
        if status != "done" or not self.needs_report or self.completion_rejections >= 1:
            return None
        s = (summary or "").strip()
        if not s:
            self.completion_rejections += 1
            return "Summary is empty. Read the actual visible content and return concrete findings before calling finish."
        is_shallow = (len(s) < 65 and bool(_SHALLOW_COMPLETION_RE.match(s))) or len(s) < 18
        if is_shallow:
            self.completion_rejections += 1
            hint = ""
            if ledger is not None and ledger.screen_count > 0:
                hint = (
                    f" You already captured {ledger.screen_count} screen(s) in the OCR ledger—extract the concrete "
                    "timestamps, names, and text rather than replying with a bare action acknowledgement."
                )
            else:
                hint = (
                    " Attempting an action is not completion: verify the target view visibly shows the requested "
                    "information (use `scan_scroll` if multi-screen) and return concrete findings."
                )
            return "Completion rejected (too shallow):" + hint
        return None
