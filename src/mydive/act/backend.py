"""Choose the OS input backend: dry-run records events, live posts them."""

from __future__ import annotations

import sys

from .quartz import DryRunBackend


def live_backend(*, background: bool = False, virtual_cursor: bool = False):
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend(background=background, virtual_cursor=virtual_cursor)
    from .quartz import QuartzBackend

    return QuartzBackend(background=background, virtual_cursor=virtual_cursor)


def make_input_backend(live: bool, *, background: bool = False, virtual_cursor: bool = False):
    return live_backend(background=background, virtual_cursor=virtual_cursor) if live else DryRunBackend()
