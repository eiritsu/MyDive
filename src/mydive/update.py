"""Update stub: GitHub release signature checks are disabled in MyDive."""

from __future__ import annotations

import argparse
import json


class UpdateError(Exception):
    pass


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("update", help="update check (disabled in local build)")
    p.add_argument("action", nargs="?", default="check")
    p.set_defaults(func=cmd_update)


def cmd_update(args: argparse.Namespace) -> int:
    print(json.dumps({"state": "disabled", "note": "Automatic GitHub updates are disabled in MyDive."}))
    return 0
