"""Choose the OS input backend: dry-run records events, live posts them."""

from __future__ import annotations

import sys

from .quartz import DryRunBackend


def live_backend(*, background: bool = False):
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend(background=background)
    from .quartz import QuartzBackend

    return QuartzBackend(background=background)


def make_input_backend(live: bool, *, background: bool = False):
    return live_backend(background=background) if live else DryRunBackend()
