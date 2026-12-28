"""Regression tests for the MyDive 0.4.0 core control/harness/input rebuild."""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from mydive.act import interrupt as interrupt_mod
from mydive.act import quartz as quartz_mod
from mydive.harness import scan as scan_mod
from mydive.safety.killswitch import KillSwitch


class CoreRebuildTests(unittest.TestCase):
    def test_ocr_mac_uses_nsdictionary(self) -> None:
        src = (ROOT / "src/mydive/ocr_mac.py").read_text(encoding="utf-8")
        self.assertIn("NSDictionary.dictionary()", src)

    def test_removed_codex_spaghetti_modules_and_refs(self) -> None:
        removed = [
            "src/mydive/act/router.py",
            "src/mydive/harness/contracts.py",
            "src/mydive/harness/controller.py",
            "src/mydive/harness/coordinator.py",
            "src/mydive/harness/observation.py",
            "src/mydive/harness/runner.py",
        ]
        for rel in removed:
            self.assertFalse((ROOT / rel).exists(), f"{rel} should be removed")
        forbidden = (
            "exhaustive_chat_scan",
            "requires_exhaustive_chat_scan",
            "task_controller",
            "execution_coordinator",
            "VirtualInputRouter",
            "ActionRunner",
            "ActionProposal",
            "observation_ref",
        )
        for path in (ROOT / "src/mydive").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"stale ref {token!r} in {path}")

    def test_scan_scroll_pane_isolation_and_regex_markers(self) -> None:
        win_info = {"bounds_norm1000": (100, 100, 900, 900)}
        ocr_lines = [
            "@220,140 昨天 | @640,140 标题栏昨天",
            "@220,420 12月27日 | @620,420 今天的消息正文",
            "@220,520 群聊A | @640,520 你好世界",
        ]
        # Scrolling the right content pane (sx=700): left sidebar '昨天'/'12月27日' and header must NOT match.
        right_filtered = scan_mod._filter_ocr_for_scroll_pane(ocr_lines, 700, 500, win_info)
        self.assertEqual(scan_mod._match_stop_markers(right_filtered, ["昨天|星期日|12月27日"]), "")

        # Adding an actual date separator inside the right pane MUST match regex marker.
        ocr_with_right_date = ocr_lines + ["@620,300 昨天 19:20"]
        right_filtered_hit = scan_mod._filter_ocr_for_scroll_pane(ocr_with_right_date, 700, 500, win_info)
        self.assertEqual(
            scan_mod._match_stop_markers(right_filtered_hit, ["昨天|星期日|12月27日"]),
            "昨天|星期日|12月27日",
        )

        # Scrolling the left sidebar (sx=240): left sidebar '昨天' SHOULD match.
        left_filtered = scan_mod._filter_ocr_for_scroll_pane(ocr_lines, 240, 500, win_info)
        self.assertEqual(
            scan_mod._match_stop_markers(left_filtered, ["昨天|12月27日"]),
            "昨天|12月27日",
        )

    def test_agent_point_and_key_tagging(self) -> None:
        quartz_mod.mark_agent_point(500.0, 400.0)
        self.assertTrue(quartz_mod.is_recent_agent_point(516.0, 408.0))  # within 20px
        self.assertFalse(quartz_mod.is_recent_agent_point(580.0, 400.0))

        quartz_mod.mark_agent_key(9)
        self.assertTrue(quartz_mod.is_recent_agent_key(9))
        self.assertFalse(quartz_mod.is_recent_agent_key(42))

    def test_user_input_monitor_ignores_tagged_events(self) -> None:
        seen: list[tuple[str, int | None]] = []
        ks = KillSwitch()
        mon = interrupt_mod.UserInputMonitor(
            ks,
            on_user_input=lambda kind, keycode, _at: seen.append((kind, keycode)),
        )
        mon.handle("mouse_move", None, tagged=True)
        mon.handle("key_down", 9, tagged=True)
        self.assertEqual(seen, [])
        self.assertEqual(mon.user_events, 0)

        mon.handle("key_down", 0, tagged=False)
        self.assertEqual(seen, [("key_down", 0)])
        self.assertEqual(mon.user_events, 1)

    def test_live_desktop_p0_p1_guards_present(self) -> None:
        src = (ROOT / "src/mydive/live/desktop.py").read_text(encoding="utf-8")
        self.assertIn(
            "if done_if_ok and posted > 0 and not truncated_multi_click and not self.brain._stopping():",
            src,
        )
        self.assertIn("self._recent_patterns.clear()", src)

    def test_loop_keyboard_focus_guard_present(self) -> None:
        src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        self.assertIn('ak in ("mydive", "electron")', src)

    def test_main_js_popover_protection_and_cursor_dedup(self) -> None:
        src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        popover_block = src[src.index("function createPopover()") : src.index("function showPopover(")]
        self.assertIn("popoverWin.setContentProtection(true)", popover_block)
        self.assertIn("lastAgentCursorSeq", src)
        self.assertIn("Number(ac.seq) !== lastAgentCursorSeq", src)

    def test_desktop_api_takeover_and_cursor_hide(self) -> None:
        src = (ROOT / "src/mydive/desktop_api.py").read_text(encoding="utf-8")
        self.assertIn("def _hide_agent_cursor(", src)
        self.assertIn('"standard": 55.0', src)
        self.assertIn("(at - anc[2]) > 0.35", src)
        self.assertIn('if kind == "key_down"', src)

    def test_scan_scroll_px_space_regression(self) -> None:
        # Exact Turn 4 regression from 20261228-191138-e4c03e.jsonl:
        # left sidebar row '@405,297 昨天 08:19' in px space inside [161, 103, 1194, 801]
        win_info = {
            "bounds_px": (161, 103, 1194, 801),
            "bounds_norm1000": (112, 110, 829, 857),
        }
        ocr_px = [
            "@324,299 老爸1205、老. | @405,297 昨天 08:19",
            "@660,500 今天的新消息",
        ]
        right_filtered = scan_mod._filter_ocr_for_scroll_pane(
            ocr_px, 650, 480, win_info, ocr_space="px"
        )
        self.assertEqual(
            scan_mod._match_stop_markers(right_filtered, ["昨天|12月27日|12月26日"]),
            "",
        )

    def test_scan_scroll_pane_diff_blocks_sidebar_jitter_leak(self) -> None:
        from mydive.local_vision import diff_ocr_content

        win_info = {"bounds_norm1000": (100, 100, 900, 900)}
        # Left sidebar jitters 08:19 -> 08:10 while right pane scrolls
        prev_ocr = [
            "@240,300 老爸1205 | @320,300 昨天 08:19 | @620,300 看不到的",
        ]
        cur_ocr = [
            "@240,300 老爸1205 | @320,300 昨天 08:10 | @620,300 肖酒消息",
        ]
        pane_prev = scan_mod._filter_ocr_for_scroll_pane(prev_ocr, 700, 500, win_info)
        pane_cur = scan_mod._filter_ocr_for_scroll_pane(cur_ocr, 700, 500, win_info)
        odiff = diff_ocr_content(pane_prev, pane_cur)
        self.assertEqual(scan_mod._match_stop_markers(odiff["added"], ["昨天|12月27日"]), "")
        self.assertTrue(any("肖酒消息" in ln for ln in odiff["added"]))

        # When all parsed tokens are in the left sidebar, must return [] (not unfiltered fallback).
        sidebar_only = ["@240,300 老爸1205 | @320,300 昨天 08:10"]
        self.assertEqual(
            scan_mod._filter_ocr_for_scroll_pane(sidebar_only, 700, 500, win_info),
            [],
        )

    def test_loop_scroll_deferred_done_and_ocr_space_guard(self) -> None:
        src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        self.assertIn(
            '_read_before_done = frozenset({"browser", "fetch", "cmd", "scan_scroll", "inspect", "scroll"})',
            src,
        )
        self.assertIn(
            'initial_ocr_lines=(self._prev_ocr_lines if self.space == "norm1000" else None)',
            src,
        )
        self.assertIn('initial_ocr_space=self.space', src)

    def test_capture_backends_prefers_sck_exclusion_with_fallback(self) -> None:
        src = (ROOT / "src/mydive/capture/backends.py").read_text(encoding="utf-8")
        self.assertIn("class _SCKWithElectronFallback:", src)
        self.assertIn('str(a.applicationName() or "") in {"MyDive", "Electron"}', src)
        self.assertIn("return _SCKWithElectronFallback(exclude_bundle_ids)", src)


if __name__ == "__main__":
    unittest.main()
