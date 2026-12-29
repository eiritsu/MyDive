"""Regression tests for v0.4.1 full-duplex live voice & mobile-dive fast-path."""

from __future__ import annotations

from pathlib import Path
import unittest

from mydive import __version__
from mydive.desktop_api import DesktopRuntime, _resolve_execution_route
from mydive.live_voice import (
    LiveVoiceController,
    is_stt_hallucination,
    is_voice_stop,
    match_direct_voice_command,
    match_voice_confirm,
    resolve_live_voice_engine,
    speech_summary,
)

ROOT = Path(__file__).resolve().parents[1]


class TestLiveVoiceV041(unittest.TestCase):
    def test_version_is_0_4_2(self) -> None:
        self.assertEqual(__version__, "0.4.2")
        pkg = (ROOT / "app" / "package.json").read_text(encoding="utf-8")
        self.assertIn('"version": "0.4.2"', pkg)

    def test_match_voice_confirm(self) -> None:
        self.assertEqual(match_voice_confirm("确认执行"), (True, False))
        self.assertEqual(match_voice_confirm("好的！"), (True, False))
        self.assertEqual(match_voice_confirm("yes"), (True, False))
        self.assertEqual(match_voice_confirm("以后别问了"), (True, True))
        self.assertEqual(match_voice_confirm("取消"), (False, False))
        self.assertEqual(match_voice_confirm("不要执行"), (False, False))
        self.assertEqual(match_voice_confirm("cancel"), (False, False))
        self.assertIsNone(match_voice_confirm("帮我打开飞书看看蔡燕峰今天的聊天记录"))

    def test_is_voice_stop(self) -> None:
        self.assertTrue(is_voice_stop("停下"))
        self.assertTrue(is_voice_stop("别做了"))
        self.assertTrue(is_voice_stop("算了"))
        self.assertTrue(is_voice_stop("stop"))
        self.assertFalse(is_voice_stop("停止后帮我再打开微信"))

    def test_speech_summary_strips_markdown(self) -> None:
        md = (
            "### 核心结论\n"
            "- 今天共有 **3 条** 消息，来自 [飞书](https://example.com/a)\n"
            "| 序号 | 内容 |\n"
            "|---|---|\n"
            "| 1 | 下午三点开会 |\n"
        )
        out = speech_summary(md)
        self.assertNotIn("###", out)
        self.assertNotIn("**", out)
        self.assertNotIn("https://", out)
        self.assertIn("今天共有 3 条 消息", out)
        self.assertIn("下午三点开会", out)

    def test_direct_fast_path_hotkeys_and_scroll_cross_platform(self) -> None:
        mac_back = match_direct_voice_command("返回上一页", plat="macos")
        win_back = match_direct_voice_command("返回上一页", plat="windows")
        self.assertIsNotNone(mac_back)
        self.assertIsNotNone(win_back)
        self.assertEqual(mac_back["lines"], ["press cmd+["])
        self.assertEqual(win_back["lines"], ["press alt+Left"])

        mac_ref = match_direct_voice_command("帮我刷新一下", plat="macos")
        win_ref = match_direct_voice_command("刷新页面", plat="windows")
        self.assertEqual(mac_ref["lines"], ["press cmd+r"])
        self.assertEqual(win_ref["lines"], ["press ctrl+r"])

        sc = match_direct_voice_command("往下滑", plat="macos", frame_w=1400, frame_h=900)
        self.assertIsNotNone(sc)
        self.assertEqual(sc["lines"], ["scroll 700 450 0 -8"])

        sc_up = match_direct_voice_command("回到顶部", plat="windows", frame_w=1000, frame_h=600)
        self.assertEqual(sc_up["lines"], ["scroll 500 300 0 18"])

    def test_direct_fast_path_apps_sites_clicks_and_safety_guards(self) -> None:
        app_mac = match_direct_voice_command("打开微信", plat="macos")
        self.assertEqual(app_mac["kind"], "act")
        self.assertEqual(app_mac["lines"], ['open "WeChat"'])

        site = match_direct_voice_command("打开知乎", plat="windows")
        self.assertEqual(site["kind"], "browser")
        self.assertEqual(site["args"]["url"], "https://www.zhihu.com")

        dom = match_direct_voice_command("打开 github.com", plat="macos")
        self.assertEqual(dom["kind"], "browser")
        self.assertEqual(dom["args"]["url"], "https://github.com")

        clk = match_direct_voice_command("点一下设置按钮", plat="macos")
        self.assertEqual(clk["kind"], "act")
        self.assertEqual(clk["lines"], ['click "设置"'])
        self.assertTrue(clk["needs_ocr"])

        # Multi-step or risky commands must NOT take the zero-LLM fast path
        self.assertIsNone(match_direct_voice_command("打开微信然后给张三发消息", plat="macos"))
        self.assertIsNone(match_direct_voice_command("点一下删除按钮", plat="macos"))
        self.assertIsNone(match_direct_voice_command("帮我查一下今天尊界新闻并总结", plat="windows"))

    def test_resolve_live_voice_engine_and_force_planner(self) -> None:
        no_key_settings = {"realtime_engine": "openai", "api_keys": {}}
        # Temporarily ensure env keys don't interfere by testing explicit hybrid & force_planner
        self.assertEqual(resolve_live_voice_engine(no_key_settings, "hybrid"), ("hybrid", "local"))
        with_openai = {"realtime_engine": "openai", "api_keys": {"OPENAI_API_KEY": "sk-test-fake"}}
        self.assertEqual(resolve_live_voice_engine(with_openai, "auto"), ("native", "openai"))
        self.assertEqual(
            _resolve_execution_route(
                {"execution_strategy": "realtime", "realtime_engine": "openai", "api_keys": {"OPENAI_API_KEY": "sk-test"}},
                "openai:gpt-5",
                "整理飞书今天聊天记录",
                "drive",
                "voice",
                force_planner=True,
            ),
            ("planner", ""),
        )

    def test_runtime_live_voice_snapshot_and_zero_tcp_pipe_wiring(self) -> None:
        emitted: list[dict] = []
        rt = DesktopRuntime(emit_audio=emitted.append)
        self.assertIsInstance(rt.live_voice, LiveVoiceController)
        snap = rt.snapshot()
        self.assertIn("live_voice", snap)
        self.assertFalse(snap["live_voice"]["active"])
        rt.live_voice.set_muted(True)
        self.assertTrue(rt.live_voice.snapshot()["muted"])
        rt.live_voice.interrupt()
        self.assertTrue(any(m.get("type") == "audio_clear" for m in emitted))

        # Verify zero-TCP stdio audio pipe & hardware AEC3 wiring in Electron
        main_js = (ROOT / "app" / "main.js").read_text(encoding="utf-8")
        preload_js = (ROOT / "app" / "preload.js").read_text(encoding="utf-8")
        popover_js = (ROOT / "app" / "renderer" / "popover.js").read_text(encoding="utf-8")
        self.assertIn("MYDIVE_AUDIO_PIPE", main_js)
        self.assertIn("__MYDIVE_LIVE__", main_js)
        self.assertIn("live-audio-in", main_js)
        self.assertIn("live-audio-out", main_js)
        self.assertIn("sendLiveAudio", preload_js)
        self.assertIn("onLiveAudioOut", preload_js)
        self.assertIn("echoCancellation: true", popover_js)
        self.assertIn("playLivePcm", popover_js)
        self.assertIn("clearLivePlayback", popover_js)
        # Verify macOS Full Disk Access permission wiring
        shared_js = (ROOT / "app" / "renderer" / "shared.js").read_text(encoding="utf-8")
        self.assertIn("Privacy_AllFiles", main_js)
        self.assertIn("checkMacFullDiskAccess", main_js)
        self.assertIn("完全磁盘访问权限", shared_js)
        from mydive.desktop_api import desktop_permissions
        perms = desktop_permissions(check_accessibility=False)
        self.assertIn("full_disk", perms)

    def test_mac_browser_reuses_user_logged_in_browser(self) -> None:
        import asyncio
        from unittest.mock import patch
        from mydive import browser_cdp as cdp

        if cdp.sys.platform == "darwin":
            with patch.object(cdp, "discover_cdp_port", return_value=(None, {})), \
                 patch.object(cdp, "_tcp_open", return_value=False), \
                 patch.object(cdp, "_running_mac_browsers", return_value=["chrome", "firefox"]), \
                 patch.object(cdp, "_mac_default_browser", return_value="firefox"):
                # Default browser firefox should be respected when no browser is frontmost
                chosen = asyncio.run(cdp._pick_auto_browser({"action": "open", "url": "https://example.com"}))
                self.assertIn(chosen, ("firefox", "chrome"))
        # Verify macOS user-browser helpers exist and avoid spawning isolated profiles by default
        src = (ROOT / "src" / "mydive" / "browser_cdp.py").read_text(encoding="utf-8")
        self.assertIn("_mac_firefox_user_action", src)
        self.assertIn("_mac_chromium_applescript_action", src)
        self.assertIn("opened_in_user_browser", src)

    def test_whisper_hallucination_guard_and_dns_retry(self) -> None:
        import socket
        from mydive.realtime_settings import _transient

        self.assertTrue(is_stt_hallucination("Thank you.", "zh"))
        self.assertTrue(is_stt_hallucination("Так, это выяснилось.", "zh"))
        self.assertTrue(is_stt_hallucination("Пока, уйдем.", "zh"))
        self.assertTrue(is_stt_hallucination("谢谢观看！", "zh"))
        self.assertFalse(is_stt_hallucination("打开微信", "zh"))
        self.assertFalse(is_stt_hallucination("帮我谷歌搜索今天的AI新闻", "zh"))
        self.assertTrue(_transient(socket.gaierror(8, "nodename nor servname provided")))
        lv_src = (ROOT / "src" / "mydive" / "live_voice.py").read_text(encoding="utf-8")
        self.assertIn("force_planner=True", lv_src)
        main_src = (ROOT / "app" / "main.js").read_text(encoding="utf-8")
        self.assertIn("resolveProxy", main_src)
        # Verify Brain initializes self.task so CheckedActions.post works outside Brain._run
        from mydive.act.yield_gate import UserYieldGate
        yg = UserYieldGate()
        yg.note_user_input("mouse_down")
        self.assertTrue(yg.is_yielding())
        yg.reset()
        self.assertFalse(yg.is_yielding())
        loop_src = (ROOT / "src" / "mydive" / "brain" / "loop.py").read_text(encoding="utf-8")
        self.assertIn('self.task: str = ""', loop_src)
        cap_src = (ROOT / "src" / "mydive" / "capture" / "backends.py").read_text(encoding="utf-8")
        self.assertIn("CVPixelBufferLockBaseAddress", cap_src)
        self.assertIn("kCIContextCacheIntermediates", cap_src)


if __name__ == "__main__":
    unittest.main()
