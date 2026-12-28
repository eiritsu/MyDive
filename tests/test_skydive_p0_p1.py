"""Tests for Skydive-grade P0 + P1 upgrades: UserYieldGate, SCStreamBackend, AXObserver, slim context."""

from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from mydive.act.executor import Executor
from mydive.act.yield_gate import USER_YIELDED_REOBSERVE, UserYieldGate
from mydive.brain.prompt import SYSTEM_PROMPT, build_context
from mydive.capture.backends import SCStreamBackend, _SCKWithElectronFallback
from mydive.clock import SessionClock
from mydive.commands import parse_line
from mydive.harness.ax_observer import AXInvalidationMonitor
from mydive.harness.fence import should_skip_initial_ocr
from mydive.safety.killswitch import KillSwitch
from mydive.types import DisplayGeometry, Frame


class _FakeGlideBackend:
    name = "fake"

    def __init__(self, on_glide):
        self._on_glide = on_glide
        self.posted = []

    def glide_to(self, x, y, *, speed="normal", stop_check=None, on_step=None):
        self._on_glide()
        if stop_check and stop_check():
            return False
        return True

    def post(self, ev):
        self.posted.append(ev)


class SkydiveP0P1Tests(unittest.TestCase):
    def test_yield_gate_cooldowns_and_auto_resume(self) -> None:
        events: list[str] = []
        gate = UserYieldGate(
            mouse_move_s=0.08,
            mouse_click_s=0.10,
            key_s=0.12,
            on_yield=lambda r: events.append(f"yield:{r}"),
            on_resume=lambda: events.append("resume"),
        )
        gate.note_user_input("mouse_move", "move")
        self.assertTrue(gate.is_yielding())
        self.assertFalse(gate.needs_fresh_frame)
        self.assertEqual(gate.interventions, 1)

        gate.note_user_input("scroll", "scroll")
        self.assertTrue(gate.needs_fresh_frame)
        self.assertEqual(gate.consume_fresh_frame(), "scroll")
        self.assertIsNone(gate.consume_fresh_frame())

        ks = KillSwitch()
        resumed = asyncio.run(gate.wait_clear(ks, poll_s=0.02))
        self.assertTrue(resumed)
        self.assertFalse(gate.is_yielding())
        self.assertIn("resume", events)

    def test_executor_yields_and_reobserves_instead_of_killing(self) -> None:
        ks = KillSwitch()
        gate = UserYieldGate(mouse_move_s=0.06, mouse_click_s=0.06, key_s=0.06)
        backend = _FakeGlideBackend(lambda: gate.note_user_input("mouse_down", "click"))
        executor = Executor(backend, SessionClock(), ks, live=True, yield_gate=gate)
        disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1000, height_pt=800, scale=1.0)
        frame = Frame(jpeg=b"", width=1000, height=800, t=0.0, display=disp)
        cmd = parse_line("click 500 400")
        assert cmd is not None
        res = asyncio.run(executor.execute(cmd, frame))
        self.assertFalse(ks.stopped)
        self.assertEqual(res.error, USER_YIELDED_REOBSERVE)
        self.assertEqual(backend.posted, [])

    def test_three_tier_capture_fallback_promotion(self) -> None:
        class _FailTier:
            name = "fail"
            closed = False

            def grab(self, _d, _m):
                raise RuntimeError("boom")

            def close(self):
                self.closed = True

        class _OkTier:
            name = "ok"

            def grab(self, _d, _m):
                return "frame"

        wrapper = _SCKWithElectronFallback.__new__(_SCKWithElectronFallback)
        t1, t2 = _FailTier(), _OkTier()
        wrapper._tiers = [t1, t2]
        wrapper._idx = 0
        wrapper.name = "init"
        self.assertEqual(wrapper.grab(None, 1280), "frame")
        self.assertTrue(t1.closed)
        self.assertEqual(wrapper.name, "ok")

    def test_scstream_backend_initializes_on_macos(self) -> None:
        if sys.platform != "darwin":
            return
        b = SCStreamBackend(["ai.mydive.app"])
        self.assertEqual(b.name, "scstream")
        b.close()

    def test_ax_observer_records_and_stops_cleanly(self) -> None:
        hits = []
        obs = AXInvalidationMonitor(on_change=lambda: hits.append(1), min_callback_interval_s=0.0)
        self.assertFalse(obs.changed_since(0.0))
        obs.record_change(now=10.0)
        self.assertTrue(obs.changed_since(9.5))
        self.assertEqual(obs.change_count, 1)
        self.assertEqual(len(hits), 1)
        obs.stop()

    def test_context_slimming_and_skip_initial_ocr(self) -> None:
        disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1000, height_pt=800, scale=1.0)
        frame = Frame(jpeg=b"", width=1000, height=800, t=1.0, display=disp)
        ctx = build_context(
            task="test",
            frame=frame,
            turn=1,
            max_turns=20,
            held="none",
            confirmed=[f"c{i}" for i in range(15)],
            feedback=[f"f{i}" for i in range(8)],
        )
        self.assertNotIn("c0;", ctx)
        self.assertIn("c7", ctx)
        self.assertNotIn("f0 |", ctx)
        self.assertIn("f4", ctx)
        self.assertIn("Do NOT append manual `wait 1000`", SYSTEM_PROMPT)
        self.assertTrue(should_skip_initial_ocr("打开微信", "Antigravity", ["WeChat"]))
        self.assertFalse(should_skip_initial_ocr("打开微信", "微信", ["WeChat"]))

    def test_persistent_pane_evidence_and_no_artificial_caps(self) -> None:
        disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1000, height_pt=800, scale=1.0)
        frame = Frame(jpeg=b"", width=1000, height=800, t=1.0, display=disp)
        ctx = build_context(
            task="read chat",
            frame=frame,
            turn=3,
            max_turns=0,
            held="none",
            confirmed=[],
            feedback=[],
            pane_evidence="Collected 17 screen(s); reached boundaries: up: matched_stop_when (昨天).",
        )
        self.assertIn("Active pane evidence (persists across turns until view changes):", ctx)
        self.assertIn("Collected 17 screen(s)", ctx)
        self.assertIn("Turn 3.", ctx)

        scan_src = (ROOT / "src/mydive/harness/scan.py").read_text(encoding="utf-8")
        self.assertIn("pane_ledger: \"ViewportLedger | None\" = None", scan_src)
        self.assertIn("min(200, int(max_steps))", scan_src)
        self.assertIn("except UserYieldedError:", scan_src)

        loop_src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        self.assertIn("def _reset_pane_memory(self)", loop_src)
        self.assertIn("self._sparse_ax_apps", loop_src)
        self.assertIn("if self.cfg.max_turns <= 0 or turn < self.cfg.max_turns:", loop_src)
        self.assertIn("await stream.aclose()", loop_src)

        live_src = (ROOT / "src/mydive/live/desktop.py").read_text(encoding="utf-8")
        self.assertNotIn("max_batches = int(self.brain.cfg.max_turns or 50)", live_src)
        self.assertIn("except UserYieldedError:", live_src)

        api_src = (ROOT / "src/mydive/desktop_api.py").read_text(encoding="utf-8")
        self.assertIn("effective_turns = raw_batches if raw_batches > 0 else 0", api_src)

    def test_intent_fast_path_and_popover_guards(self) -> None:
        from mydive.intent import understand_intent

        class _NeverCallProvider:
            def stream(self, *args, **kwargs):
                raise AssertionError("LLM intent should not be called for clear tasks")

        plan = asyncio.run(
            understand_intent("读取微信“三兄弟”群聊，今天的聊天内容", _NeverCallProvider(), matched_apps=["WeChat"])
        )
        self.assertEqual(plan.kind, "inspect_report")
        self.assertFalse(plan.source_llm)

        plan_app = asyncio.run(understand_intent("打开微信看一下", _NeverCallProvider(), matched_apps=["WeChat"]))
        self.assertFalse(plan_app.source_llm)

        pop_src = (ROOT / "app/renderer/popover.js").read_text(encoding="utf-8")
        self.assertIn('src === "voice" && input.dataset.optimizedText !== text', pop_src)
        self.assertIn('if (mode === "drive") input.blur();', pop_src)
        self.assertIn('if (state.status !== "working") window.mydive.activatePopover?.();', pop_src)

    def test_universal_three_patches(self) -> None:
        cmd_auto = parse_line('scan_scroll up "昨天|星期日"')
        assert cmd_auto is not None
        self.assertEqual(cmd_auto.args["max_steps"], 0)
        cmd_30 = parse_line('scan_scroll up 30 "昨天"')
        assert cmd_30 is not None
        self.assertEqual(cmd_30.args["max_steps"], 30)

        lv_src = (ROOT / "src/mydive/local_vision.py").read_text(encoding="utf-8")
        self.assertIn("winfo = frontmost_window_info(frame)", lv_src)

        loop_src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        self.assertIn("from contextlib import nullcontext, suppress", loop_src)
        self.assertIn('if turn_has_typed and p.verb in ("click_text", "scan_scroll"):', loop_src)
        self.assertIn('if turn_has_nav_click and p.verb == "scan_scroll":', loop_src)
        self.assertIn("blind_followup_deferred", loop_src)

    def test_mac_dock_visibility_follows_settings_and_setup_windows(self) -> None:
        import json

        pkg = json.loads((ROOT / "app/package.json").read_text(encoding="utf-8"))
        self.assertIs(pkg["build"]["mac"]["extendInfo"].get("LSUIElement"), True)

        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn("function syncMacDockVisibility(focusWin = null)", main_src)
        self.assertIn("app.dock.show()", main_src)
        self.assertIn("app.dock.hide()", main_src)
        self.assertIn("syncMacDockVisibility(settingsWin);", main_src)
        self.assertIn("syncMacDockVisibility(setupWin);", main_src)
        self.assertIn(
            'settingsWin.on("closed", () => {\n    settingsWin = null;\n    syncMacDockVisibility();\n  });',
            main_src,
        )
        self.assertIn(
            'setupWin.on("closed", () => {\n    setupWin = null;\n    syncMacDockVisibility();\n    if (!isQuitting) togglePopover();\n  });',
            main_src,
        )
        self.assertIn('app.on("activate", () => {\n  if (setupWin && !setupWin.isDestroyed()) {', main_src)
        self.assertIn("if (settingsWin && !settingsWin.isDestroyed()) {", main_src)

    def test_dynamic_three_column_and_four_column_pane_isolation(self) -> None:
        from mydive.harness.scan import (
            _detect_pane_bounds_from_motion,
            _extract_pane_header,
            _filter_ocr_for_scroll_pane,
        )

        # Synthetic 3-column layout matching Lark-like geometry in norm1000:
        # window bounds [100, 100, 900, 900] (w=800, h=800)
        # left rail rx~0.05 (x=140), middle chat list rx~0.24..0.48 (x=292..484),
        # pinned top title at ry~0.047 (y=138), pinned sub-tabs at ry~0.124 (y=199),
        # scrolling right chat pane rx~0.56..0.92 (x=548..836)
        win_info = {"bounds_norm1000": (100, 100, 900, 900), "owner": "飞书"}
        static_chrome = [
            "@140,260 消息",
            "@140,420 日历",
            "@140,580 通讯录",
            "@292,280 研发沟通 | @480,280 15:04",
            "@292,420 运营周报 | @480,420 14:02",
            "@292,560 浙江炽云 | @480,560 12:40",
            "@292,700 昨天管理 | @480,700 昨天",
            "@560,138 蔡燕峰 | @640,138 （Miska）",
            "@560,199 ●消息 | @640,199 ■文件 | @740,199 云文档＋",
        ]
        prev_ocr = static_chrome + [
            "@560,340 今天早上的第一条消息",
            "@560,480 第二条确认方案",
            "@560,620 第三条回复内容",
        ]
        cur_ocr = static_chrome + [
            "@560,490 今天早上的第一条消息",
            "@560,630 第二条确认方案",
            "@560,770 第三条回复内容",
            "@560,350 更早一条消息",
        ]
        # Scroll point in right chat pane (x=660 -> rx=0.70)
        bounds = _detect_pane_bounds_from_motion(prev_ocr, cur_ocr, 660, 480, win_info)
        self.assertIsNotNone(bounds)
        assert bounds is not None
        left_rx, right_rx, top_ry, bottom_ry = bounds
        self.assertGreater(left_rx, 0.49)
        self.assertLess(left_rx, 0.56)
        self.assertEqual(right_rx, 1.0)
        self.assertGreater(top_ry, 0.13)
        self.assertLess(top_ry, 0.17)

        kept = _filter_ocr_for_scroll_pane(prev_ocr, 660, 480, win_info, pane_bounds=bounds)
        joined = "\n".join(kept)
        self.assertIn("今天早上的第一条消息", joined)
        self.assertIn("第二条确认方案", joined)
        self.assertIn("第三条回复内容", joined)
        for leak in ("15:04", "14:02", "12:40", "昨天管理", "●消息", "■文件", "云文档＋", "通讯录"):
            self.assertNotIn(leak, joined)

        hdr = _extract_pane_header(prev_ocr, bounds, win_info, sx=660)
        self.assertEqual(hdr, "蔡燕峰 | （Miska）")

        # 1-column full-width scrolling layout (equal row spacing must NOT fake pinned!)
        one_col_prev = ["@450,300 line_alpha", "@450,450 line_beta", "@450,600 line_gamma"]
        one_col_cur = ["@450,450 line_alpha", "@450,600 line_beta", "@450,750 line_gamma", "@450,300 line_zero"]
        b1 = _detect_pane_bounds_from_motion(one_col_prev, one_col_cur, 500, 500, win_info)
        self.assertIsNotNone(b1)
        assert b1 is not None
        self.assertEqual(b1[0], 0.0)
        self.assertEqual(b1[1], 1.0)

        # 4-column layout with pinned right drawer around rx~0.83 (x=764)
        drawer = ["@764,300 成员列表", "@764,450 置顶消息", "@764,600 群公告"]
        four_prev = static_chrome + drawer + [
            "@560,340 主聊天消息A",
            "@560,480 主聊天消息B",
            "@560,620 主聊天消息C",
        ]
        four_cur = static_chrome + drawer + [
            "@560,490 主聊天消息A",
            "@560,630 主聊天消息B",
            "@560,770 主聊天消息C",
            "@560,350 主聊天消息0",
        ]
        b4 = _detect_pane_bounds_from_motion(four_prev, four_cur, 610, 480, win_info)
        self.assertIsNotNone(b4)
        assert b4 is not None
        self.assertGreater(b4[0], 0.49)
        self.assertLess(b4[1], 0.82)

    def test_dsml_trailing_tag_stripping_and_timeout_default(self) -> None:
        from mydive.brain.loop import BrainConfig
        from mydive.commands import Command, LineParser

        parser = LineParser(width=1440, height=935)
        parsed = parser.feed(
            "scroll 950 550 0 15</｜｜DSML｜｜ parameter>\n"
            "</｜｜DSML｜｜ invoke>\n"
            "</｜｜DSML｜｜ calls>\n"
        )
        self.assertEqual(len(parsed), 1)
        cmd = parsed[0]
        self.assertIsInstance(cmd, Command)
        self.assertEqual(cmd.verb, "scroll")
        self.assertEqual(cmd.args, {"x": 950, "y": 550, "dx": 0, "dy": 15})
        self.assertEqual(BrainConfig().planner_stream_timeout_s, 60.0)

    def test_siri_tray_popover_behavior_and_flowing_glow(self) -> None:
        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn('tray.on("click", (_event, bounds) => togglePopover(bounds))', main_src)
        self.assertIn("tray.getBounds", main_src)
        self.assertIn("let popoverPinned = false;", main_src)
        self.assertIn("!isQuitting && !popoverPinned", main_src)
        self.assertNotIn("else if (!setupWin && !settingsWin && !popoverWin?.isVisible()) togglePopover();", main_src)
        self.assertNotIn("app.hide();", main_src)

        preload_src = (ROOT / "app/preload.js").read_text(encoding="utf-8")
        self.assertIn("setPopoverPinned:", preload_src)

        css_src = (ROOT / "app/renderer/popover.css").read_text(encoding="utf-8")
        for token in ("@keyframes siriFlow", ".siri-shell", ".siri-glow", ".siri-rim"):
            self.assertIn(token, css_src)

        html_src = (ROOT / "app/renderer/popover.html").read_text(encoding="utf-8")
        for token in ('id="btnOrb"', 'class="siri-glow"', 'class="siri-rim"'):
            self.assertIn(token, html_src)

    def test_earlier_date_divider_auto_stop(self) -> None:
        from datetime import date
        from mydive.harness.scan import _match_stop_markers

        ref = date(2026, 12, 28)  # Monday
        markers = ["昨天|前天|12月27|12月26|周六|周五"]
        self.assertEqual(_match_stop_markers(["@600,320 12月25日"], markers, today=ref), "12月25日")
        self.assertEqual(_match_stop_markers(["@600,320 12月23日 14:20"], markers, today=ref), "12月23日 14:20")
        self.assertEqual(_match_stop_markers(["@600,320 2026-12-20"], markers, today=ref), "2026-12-20")
        self.assertEqual(_match_stop_markers(["@600,320 星期四"], markers, today=ref), "星期四")
        # Must NOT stop on today, future dates, or long prose mentioning earlier dates
        self.assertEqual(_match_stop_markers(["@600,320 12月28日"], markers, today=ref), "")
        self.assertEqual(_match_stop_markers(["@600,320 周一"], markers, today=ref), "")
        self.assertEqual(_match_stop_markers(["@600,320 12月31日"], markers, today=ref), "")
        self.assertEqual(_match_stop_markers(["@600,320 1月2日"], markers, today=ref), "")
        self.assertEqual(
            _match_stop_markers(["@600,320 我记得12月25日那天我们讨论过这个需求方案"], markers, today=ref),
            "",
        )

    def test_unified_ui_and_interrupted_icon_buttons(self) -> None:
        api_src = (ROOT / "src/mydive/desktop_api.py").read_text(encoding="utf-8")
        self.assertIn("def dismiss_interrupted(", api_src)
        self.assertIn('"/api/task/dismiss"', api_src)

        pop_js = (ROOT / "app/renderer/popover.js").read_text(encoding="utf-8")
        for token in ("btnResumeTask", "btnDismissTask", "/api/task/dismiss"):
            self.assertIn(token, pop_js)

        theme_css = (ROOT / "app/renderer/theme.css").read_text(encoding="utf-8")
        self.assertNotIn("#2AD4BF", theme_css)
        self.assertIn(".btn-ghost", theme_css)

        setup_css = (ROOT / "app/renderer/setup.css").read_text(encoding="utf-8")
        self.assertNotIn("#56ebd4", setup_css)

    def test_popover_active_visibility_3s_autohide_and_instant_stop(self) -> None:
        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn("acceptFirstMouse: true", main_src)
        self.assertIn('ipcMain.on("stop-task",', main_src)

        preload_src = (ROOT / "app/preload.js").read_text(encoding="utf-8")
        self.assertIn("stopTask:", preload_src)

        css_src = (ROOT / "app/renderer/popover.css").read_text(encoding="utf-8")
        self.assertIn(".icon-pill-danger", css_src)
        self.assertIn(".icon-pill.stopping", css_src)

        js_src = (ROOT / "app/renderer/popover.js").read_text(encoding="utf-8")
        for token in (
            'addEventListener("pointerdown"',
            "scheduleFinishedCollapse(3000)",
            "icon-pill-danger",
            "window.mydive.stopTask",
        ):
            self.assertIn(token, js_src)

    def test_scan_scroll_down_probes_bottom_and_stops_on_boundary(self) -> None:
        from datetime import date
        from unittest.mock import patch
        from mydive.harness.scan import _match_stop_markers, run_scan_scroll

        self.assertEqual(
            _match_stop_markers(
                ["@600,320 12月25日"],
                ["昨天|12月27日"],
                allow_earlier_date=False,
                today=date(2026, 12, 28),
            ),
            "",
        )

        class _FakeClock:
            def now(self) -> float:
                return 10.0

        class _FakeRing:
            def __init__(self, f):
                self._f = f

            def newest(self):
                return self._f

            async def wait_change_after(self, *_args, **_kwargs):
                return None

            async def wait_for(self, *_args, **_kwargs):
                return None

        class _FakeBrain:
            def __init__(self, f):
                self.ring = _FakeRing(f)
                self.clock = _FakeClock()
                self.killswitch = KillSwitch()
                self.logs = []

            def frontmost_app(self) -> str:
                return "飞书"

            def _stopping(self) -> bool:
                return False

            def print(self, _msg: str) -> None:
                pass

            def _log(self, kind: str, **kw) -> None:
                self.logs.append((kind, kw))

        class _FakeActions:
            def __init__(self, brain):
                self.brain = brain
                self.posted = []

            async def post(self, lines, _frame, space="norm1000"):
                self.posted.append((lines, space))

        disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1000, height_pt=800, scale=1.0)
        frame = Frame(jpeg=b"", width=1000, height=800, t=1.0, seq=1, display=disp)
        brain = _FakeBrain(frame)
        acts = _FakeActions(brain)
        ocr_lines = ["@650,400 12月25日", "@650,520 最后一条消息"]

        with patch("mydive.local_vision.frontmost_window_info", return_value={"owner": "飞书", "bounds_norm1000": (100, 100, 900, 900)}), \
             patch("mydive.local_vision.ocr_region_norm1000", return_value=(ocr_lines, 1000, 800)):
            res = asyncio.run(
                run_scan_scroll(
                    acts,
                    frame,
                    direction="down",
                    stop_when=["昨天", "12月25日"],
                )
            )
        self.assertEqual(res.steps_executed, 1)
        self.assertEqual(res.stopped_reason, "boundary_reached")
        self.assertIn("cannot scroll further down", res.to_payload().get("edge_note", ""))

    def test_windows_parity_and_macos15_to_27_compatibility(self) -> None:
        win_src = (ROOT / "src/mydive/act/windows.py").read_text(encoding="utf-8")
        self.assertIn("mark_agent_point", win_src)
        self.assertIn("mark_agent_key", win_src)

        int_win_src = (ROOT / "src/mydive/act/interrupt_win.py").read_text(encoding="utf-8")
        for token in ("monitor.last_pointer", "is_recent_agent_point", "is_recent_agent_key", "0xE7"):
            self.assertIn(token, int_win_src)

        ax_src = (ROOT / "src/mydive/harness/ax_observer.py").read_text(encoding="utf-8")
        for token in ("_run_macos", "_run_windows", "SetWinEventHook"):
            self.assertIn(token, ax_src)

        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn("if (!IS_MAC && !IS_WIN) return;", main_src)
        self.assertIn("Menu.setApplicationMenu(null);", main_src)

        win_apps_src = (ROOT / "src/mydive/act/win_apps.py").read_text(encoding="utf-8")
        for token in ('"feishu"', '"weixin"', '"浏览器"'):
            self.assertIn(token, win_apps_src)

        ocr_mac_src = (ROOT / "src/mydive/ocr_mac.py").read_text(encoding="utf-8")
        self.assertIn("NSDictionary.dictionary()", ocr_mac_src)

    def test_windows_icon_and_bottom_right_popover_guard(self) -> None:
        ico_path = ROOT / "app/assets/icon.ico"
        self.assertTrue(ico_path.is_file(), "app/assets/icon.ico must exist")
        self.assertEqual(ico_path.read_bytes()[:4], b"\x00\x00\x01\x00")

        nsh_path = ROOT / "app/build/installer.nsh"
        self.assertTrue(nsh_path.is_file(), "app/build/installer.nsh must exist")
        nsh_src = nsh_path.read_text(encoding="utf-8")
        self.assertIn("SHChangeNotify", nsh_src)
        self.assertIn("0x00002000", nsh_src)
        self.assertIn("app-icon-${VERSION}.ico", nsh_src)
        self.assertIn("ie4uinit.exe", nsh_src)

        build_cjs_src = (ROOT / "app/build-native.cjs").read_text(encoding="utf-8")
        self.assertIn("app-icon-${version}.ico", build_cjs_src)

        import json
        pkg = json.loads((ROOT / "app/package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg["build"]["win"]["icon"], "assets/icon.ico")
        nsis = pkg["build"]["nsis"]
        for key in ("installerIcon", "uninstallerIcon", "installerHeaderIcon"):
            self.assertEqual(nsis[key], "assets/icon.ico")
        self.assertEqual(nsis["include"], "build/installer.nsh")

        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        for token in (
            "WIN_APP_ICON",
            "isPositioningPopover",
            "computePopoverBounds",
            "applyPopoverBounds",
            "movable: IS_MAC",
        ):
            self.assertIn(token, main_src)

    def test_click_text_not_found_skips_turn_without_triggering_killswitch(self) -> None:
        from unittest.mock import patch
        from mydive.brain.loop import Brain
        from mydive.clock import ActionTiming, SessionClock
        from mydive.commands import Command
        from mydive.safety.gate import SafetyGate
        from mydive.types import DisplayGeometry, Frame

        class _FakeRing:
            def __init__(self, f):
                self._f = f

            def newest(self):
                return self._f

        class _FakeExec:
            def __init__(self, ks):
                self.killswitch = ks
                self.held = set()
                self.ran = []

            async def execute(self, cmd, _frame):
                self.ran.append(cmd)
                from mydive.types import ExecResult
                return ExecResult(cmd)

            def release_all(self):
                return []

        ks = KillSwitch()
        disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1000, height_pt=800, scale=1.0)
        frame = Frame(jpeg=b"", width=1000, height=800, t=1.0, seq=1, display=disp)
        brain = Brain(
            provider=object(),
            decider=None,
            ring=_FakeRing(frame),
            executor=_FakeExec(ks),
            gate=SafetyGate(decider=None),
            clock=SessionClock(),
            killswitch=ks,
        )
        brain.task = "test"
        cmd1 = Command("click_text", {"text": "不存在的文本"}, 'click "不存在的文本"', 1)
        cmd2 = Command("wait", {"ms": 100}, "wait 100", 2)
        t1 = ActionTiming(turn=1, index=1, command=cmd1.as_written, frame_t=1.0, request_t=1.0, headers_t=1.0, line_start_t=1.0, line_done_t=1.0)
        t2 = ActionTiming(turn=1, index=2, command=cmd2.as_written, frame_t=1.0, request_t=1.0, headers_t=1.0, line_start_t=1.0, line_done_t=1.0)

        with patch("mydive.local_vision.frontmost_window_info", return_value={"owner": "msedge", "bounds_px": (0, 0, 1000, 800)}), \
             patch("mydive.local_vision.find_text_target", return_value={"ok": False, "candidates": ["结果A"]}):
            asyncio.run(brain._dispatch(cmd1, t1, frame))
            asyncio.run(brain._dispatch(cmd2, t2, frame))

        self.assertFalse(ks.stopped, "click_text not found must not trigger killswitch")
        self.assertTrue(brain._turn_aborted)
        self.assertTrue(t2.extra.get("skipped"))
        self.assertTrue(any("Visible OCR candidates: 结果A" in msg for msg in brain.feedback))

        loop_src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        for line_check in ('"quit shortcut blocked"', '"focus drifted"', '"click_text not found"'):
            self.assertNotIn(f"_stop_on_refused(cmd, {line_check})", loop_src)

    def test_windows_cdp_profile_isolation_and_tcp_fallback(self) -> None:
        from unittest.mock import patch
        from mydive import browser_cdp as cdp

        p_edge = cdp._browser_profile_dir(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "pipe")
        p_chrome = cdp._browser_profile_dir(r"C:\Program Files\Google\Chrome\Application\chrome.exe", "pipe")
        self.assertEqual(p_edge.name, "cdp-pipe-edge")
        self.assertEqual(p_chrome.name, "cdp-pipe-chrome")
        self.assertNotEqual(p_edge, p_chrome)

        cdp._WIN_PIPE_FAILED_AT.clear()
        with patch.object(cdp.sys, "platform", "win32"), \
             patch.object(cdp, "_get_win_pipe", return_value=(None, False)), \
             patch.object(cdp, "discover_cdp_port", return_value=(None, {})), \
             patch.object(cdp, "_win_pipe_action_sync", side_effect=RuntimeError("CDP pipe closed while waiting for response")), \
             patch.object(cdp, "launch_cdp_browser", return_value={"ok": True, "browser_kind": "chromium", "port": 9222, "launched": True}) as mock_launch:
            res = asyncio.run(cdp._browser_dispatch_inner("launch", "edge", {"url": "https://www.bing.com"}))
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("port"), 9222)
        mock_launch.assert_called_once()
        self.assertEqual(mock_launch.call_args.kwargs.get("prefer"), "edge")
        cdp._WIN_PIPE_FAILED_AT.clear()

    def test_toolbar_only_ax_triggers_ocr_guard(self) -> None:
        loop_src = (ROOT / "src/mydive/brain/loop.py").read_text(encoding="utf-8")
        self.assertIn("_body_cnt < 6", loop_src)
        self.assertIn("if not skip_init_ocr and _need_ocr:", loop_src)

    def test_popover_passive_show_preserves_3s_autohide_timer(self) -> None:
        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn('{ interactive: true, wasVisible }', main_src)
        self.assertIn('{ interactive: false, wasVisible }', main_src)

        preload_src = (ROOT / "app/preload.js").read_text(encoding="utf-8")
        self.assertIn('(_e, opts) => fn(opts || {})', preload_src)

        pop_src = (ROOT / "app/renderer/popover.js").read_text(encoding="utf-8")
        self.assertIn('document.hasFocus() && document.activeElement === input', pop_src)
        self.assertIn('const interactive = opts?.interactive !== false;', pop_src)
        self.assertIn('if (!input.value.trim()) input.blur();', pop_src)

    def test_agent_cursor_poll_disabled_when_idle_and_deduped(self) -> None:
        main_src = (ROOT / "app/main.js").read_text(encoding="utf-8")
        self.assertIn(
            "if (!popoverPinned || agentCursorPollInFlight || Date.now() - lastAgentCursorIpcAt < 3000) return;",
            main_src,
        )
        self.assertIn("lastAgentCursorSeq", main_src)
        self.assertIn("lastAgentCursorIpcAt = Date.now();", main_src)

        pop_src = (ROOT / "app/renderer/popover.js").read_text(encoding="utf-8")
        self.assertIn("window.mydive.updateAgentCursor?.(ac);", pop_src)

    def test_cdp_port_discovery_separates_chrome_and_edge(self) -> None:
        from unittest.mock import patch
        from mydive import browser_cdp as cdp

        edge_info = {"Browser": "Edg/159.0.4402.78", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/x"}
        chrome_info = {"Browser": "Chrome/159.0.8154.113", "webSocketDebuggerUrl": "ws://127.0.0.1:9223/y"}
        self.assertTrue(cdp._cdp_info_matches_browser(edge_info, "edge"))
        self.assertFalse(cdp._cdp_info_matches_browser(edge_info, "chrome"))
        self.assertTrue(cdp._cdp_info_matches_browser(chrome_info, "chrome"))
        self.assertFalse(cdp._cdp_info_matches_browser(chrome_info, "edge"))

        def fake_http(port, path, **_kw):
            if port == 9222:
                return edge_info
            if port == 9223:
                return chrome_info
            raise OSError("closed")

        with patch.object(cdp, "_http_json", side_effect=fake_http):
            p_chrome, _ = cdp.discover_cdp_port(browser="chrome")
            p_edge, _ = cdp.discover_cdp_port(browser="edge")
        self.assertEqual(p_chrome, 9223)
        self.assertEqual(p_edge, 9222)

    def test_windows_prefers_pipe_over_lingering_tcp_port(self) -> None:
        from unittest.mock import patch
        from mydive import browser_cdp as cdp

        cdp._WIN_PIPE_FAILED_AT.clear()
        with patch.object(cdp.sys, "platform", "win32"), \
             patch.object(cdp, "_get_win_pipe", return_value=(None, False)), \
             patch.object(cdp, "discover_cdp_port", return_value=(9222, {"Browser": "Chrome/159.0"})) as mock_tcp, \
             patch.object(cdp, "_win_pipe_action_sync", return_value={"ok": True, "transport": "pipe", "text": "hello"}) as mock_pipe:
            res = asyncio.run(cdp._browser_dispatch_inner("read", "chrome", {}))
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("transport"), "pipe")
        mock_pipe.assert_called_once()
        mock_tcp.assert_not_called()

    def test_windows_pipe_retries_with_isolated_profile_on_lock(self) -> None:
        from unittest.mock import patch
        from mydive import browser_cdp as cdp

        seen_profiles = []
        sentinel = object()

        def fake_pipe(exe, initial_url="about:blank", *, profile_dir=None):
            seen_profiles.append(profile_dir)
            if len(seen_profiles) == 1:
                raise RuntimeError("CDP pipe closed while waiting for response")
            return sentinel

        with patch.object(cdp, "_WindowsCdpPipe", side_effect=fake_pipe), \
             patch.object(cdp, "_prune_stale_pipe_profiles"):
            got = cdp._spawn_win_pipe_with_retry(r"C:\Program Files\Google\Chrome\Application\chrome.exe", "https://www.bing.com")

        self.assertIs(got, sentinel)
        self.assertEqual(len(seen_profiles), 2)
        self.assertEqual(seen_profiles[0].name, "cdp-pipe-chrome")
        self.assertTrue(seen_profiles[1].name.startswith("cdp-pipe-chrome-"))
        # Clean up temp isolated dir created in local HOME during test.
        import shutil
        if seen_profiles[1] and seen_profiles[1].exists() and seen_profiles[1].name.startswith("cdp-pipe-chrome-"):
            shutil.rmtree(seen_profiles[1], ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
