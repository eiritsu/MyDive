"""Lightweight, app-agnostic Agent Harness for MyDive.

Unifies the two lessons learned from SkyDive (DisplayFrameFence + TaskCheckpoint notes)
and cua_node (AX Diff + multi-step local execution + visible-outcome completion gate)
into one compact, zero-app-hardcoding runtime usable by Realtime, Planner, and MCP.
"""

from .fence import FrameFence, should_skip_initial_ocr
from .scan import ScanScrollResult, run_scan_scroll
from .state import TaskState, compute_ax_diff

__all__ = [
    "FrameFence",
    "ScanScrollResult",
    "TaskState",
    "compute_ax_diff",
    "run_scan_scroll",
    "should_skip_initial_ocr",
]
