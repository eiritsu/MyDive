"""Regression tests for v0.4.2 SessionStore History, Quick Indexer, and Embedded Pi Extensions."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

from mydive import __version__
from mydive.history_store import SessionStore
from mydive.quick_index import QuickIndexer, _fuzzy_score

ROOT = Path(__file__).resolve().parents[1]


class TestV042Phase1History(unittest.TestCase):
    def test_version_metadata(self) -> None:
        self.assertEqual(__version__, "0.4.2")
        pkg = (ROOT / "app" / "package.json").read_text(encoding="utf-8")
        self.assertIn('"version": "0.4.2"', pkg)

    def test_session_store_crud_and_transparent_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mydive_hist_") as td:
            root = Path(td)
            store = SessionStore(root=root)
            now = time.time()
            t1 = {
                "id": "s-001",
                "title": "打开微信查看三兄弟群聊",
                "mode": "drive",
                "route": "planner",
                "source": "voice",
                "planner_model": "deepseek-chat",
                "state": "done",
                "started": now - 15.0,
                "ended": now - 10.0,
                "steps": [
                    {"id": "1", "text": "激活微信", "status": "done"},
                    {"id": "2", "text": "读取聊天内容", "status": "done"},
                ],
            }
            t2 = {
                "id": "s-002",
                "title": "排查飞书三栏消息",
                "mode": "drive",
                "route": "joint",
                "source": "desktop",
                "planner_model": "gpt-5.4",
                "state": "stopped",
                "started": now - 5.0,
                "ended": now - 1.0,
                "steps": [{"id": "1", "text": "切换到飞书", "status": "stopped"}],
            }
            store.record_task_finish(t1, "三兄弟今天讨论了午饭", False)
            store.record_task_finish(t2, "用户主动停止", True)

            # Create fake runtime cache files under runs/ and screenshots/
            (root / "screenshots").mkdir(parents=True, exist_ok=True)
            (root / "screenshots" / "shot.jpg").write_bytes(b"x" * 4096)

            # Order must be newest first
            rows = store.list_sessions()
            self.assertEqual([r["id"] for r in rows], ["s-002", "s-001"])

            # Filter by query & status
            q_rows = store.list_sessions(q="三兄弟")
            self.assertEqual([r["id"] for r in q_rows], ["s-001"])
            err_rows = store.list_sessions(status="error")
            self.assertEqual([r["id"] for r in err_rows], ["s-002"])
            done_rows = store.list_sessions(status="done")
            self.assertEqual([r["id"] for r in done_rows], ["s-001"])

            # Detail includes steps & events from JSONL
            detail = store.get_session("s-001")
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(len(detail["steps"]), 2)
            self.assertEqual(detail["summary"], "三兄弟今天讨论了午饭")

            # Disk breakdown separates sessions vs cache
            bd = store.disk_breakdown()
            self.assertEqual(bd["session_count"], 2)
            self.assertGreater(bd["sessions_bytes"], 0)
            self.assertGreaterEqual(bd["cache_bytes"], 4096)
            self.assertEqual(bd["total_bytes"], bd["sessions_bytes"] + bd["cache_bytes"])

            # Clear cache_only keeps sessions intact
            c1 = store.clear(scope="cache_only")
            self.assertEqual(c1["scope"], "cache_only")
            self.assertGreaterEqual(c1["freed_bytes"], 4096)
            self.assertEqual(len(store.list_sessions()), 2)

            # Delete single session
            d1 = store.delete_session("s-001")
            self.assertTrue(d1["ok"])
            self.assertEqual([r["id"] for r in store.list_sessions()], ["s-002"])

            # Clear all wipes remaining sessions
            c2 = store.clear(scope="all")
            self.assertEqual(c2["scope"], "all")
            self.assertEqual(len(store.list_sessions()), 0)

    def test_settings_ui_history_placement_and_no_scrollbar(self) -> None:
        html = (ROOT / "app" / "renderer" / "settings.html").read_text(encoding="utf-8")
        sys_idx = html.index('data-pane="system"')
        hist_idx = html.index('data-pane="history"')
        about_idx = html.index('data-pane="about"')
        self.assertLess(sys_idx, hist_idx)
        self.assertLess(hist_idx, about_idx)
        self.assertIn(".history-scroll", html)
        self.assertIn("scrollbar-width: none", html)
        self.assertIn(".history-scroll::-webkit-scrollbar", html)

        js = (ROOT / "app" / "renderer" / "settings.js").read_text(encoding="utf-8")
        self.assertIn("function renderHistory", js)
        self.assertIn("btnCleanCache", js)
        self.assertIn("btnClearAllHistory", js)


class TestV042Phase2QuickIndex(unittest.TestCase):
    def test_fuzzy_score_and_local_sqlite_indexer(self) -> None:
        self.assertGreater(_fuzzy_score("vscode", "Visual Studio Code", ("vscode", "编辑器")), 70.0)
        self.assertGreater(_fuzzy_score("vsc", "Visual Studio Code"), 35.0)
        self.assertEqual(_fuzzy_score("zzzzzz", "Visual Studio Code"), 0.0)

        with tempfile.TemporaryDirectory(prefix="mydive_qidx_") as td:
            root = Path(td)
            ws = root / "workspace"
            (ws / "demo_project").mkdir(parents=True)
            (ws / "demo_project" / "hello_world.py").write_text("print('ok')\n", encoding="utf-8")
            (ws / "季度预算表.xlsx").write_bytes(b"fake")

            idx = QuickIndexer(root=root / "data", extra_dirs=[ws])
            st = idx.reindex_files()
            self.assertGreaterEqual(st["indexed_files"], 3)

            res = idx.search("hello_world", kind="file", limit=10)
            names = [it["name"] for it in res["items"]]
            self.assertIn("hello_world.py", names)

            res_cn = idx.search("季度预算", kind="file", limit=10)
            self.assertTrue(any("季度预算表.xlsx" in it["name"] for it in res_cn["items"]))

            res_dir = idx.search("demo_project", kind="folder", limit=10)
            self.assertTrue(any(it["kind"] == "folder" and it["name"] == "demo_project" for it in res_dir["items"]))

    def test_popover_has_quick_search_button_and_panel(self) -> None:
        html = (ROOT / "app" / "renderer" / "popover.html").read_text(encoding="utf-8")
        js = (ROOT / "app" / "renderer" / "popover.js").read_text(encoding="utf-8")
        css = (ROOT / "app" / "renderer" / "popover.css").read_text(encoding="utf-8")
        self.assertIn('id="btnQuick"', html)
        self.assertIn('id="quickPanel"', html)
        self.assertIn('id="attachBar"', html)
        self.assertIn("/api/quick/search", js)
        self.assertIn("/api/quick/launch", js)
        self.assertIn("搜索应用或文件…", js)
        self.assertIn(".quick-list::-webkit-scrollbar", css)
        self.assertIn("white-space: nowrap", css)
        self.assertIn("[hidden]", css)
        self.assertIn('input.value = "";\n      resizeInput();', js)


class TestV042PostRunOpener(unittest.TestCase):
    def test_workspace_resolution_and_post_run_routing(self) -> None:
        from unittest.mock import patch
        from mydive import agent_runners as ar

        with tempfile.TemporaryDirectory(prefix="mydive_post_") as td:
            fake_home = Path(td)
            fake_desktop = fake_home / "Desktop"
            fake_desktop.mkdir()

            with patch.object(Path, "home", return_value=fake_home):
                # 1. Word doc prompt must NOT create a folder named `report.docx` or `mydive-project-*`
                ws_doc = ar.resolve_project_workspace("在桌面生成一个名为 report.docx 的 Word 文档", {})
                self.assertEqual(ws_doc.resolve(), fake_desktop.resolve())
                self.assertFalse((fake_desktop / "report.docx").exists())
                self.assertEqual(list(fake_desktop.iterdir()), [])

                # 2. Subfolder + doc filename must resolve to subfolder, not filename
                ws_sub = ar.resolve_project_workspace("在桌面 win_test_demo 目录生成一个名为 report.docx 的 Word 文档", {})
                self.assertEqual(ws_sub.resolve(), (fake_desktop / "win_test_demo").resolve())

                # 3. Code task creating a subfolder on Desktop -> opens the actual result folder, NOT Desktop
                before = ar._snapshot_workspace(fake_desktop)
                started = time.time() - 1.0
                proj_dir = fake_desktop / "测试目录"
                proj_dir.mkdir()
                py_file = proj_dir / "test.py"
                py_file.write_text("print('hi')\n", encoding="utf-8")

                with patch.object(ar, "open_in_ide", return_value="vscode") as m_ide, patch.object(
                    ar, "open_with_default_app", return_value=True
                ) as m_def:
                    post = ar._open_post_run_result(
                        "在桌面创建一个测试目录，创建一个测试py文件",
                        fake_desktop,
                        before,
                        started,
                        [py_file],
                        f"已创建 {py_file}",
                        {},
                    )
                    m_def.assert_not_called()
                    m_ide.assert_called_once()
                    opened_path = m_ide.call_args.args[0]
                    self.assertEqual(opened_path.resolve(), proj_dir.resolve())
                    self.assertEqual(Path(post["workspace"]).resolve(), proj_dir.resolve())
                    self.assertEqual(post["opened_ide"], "vscode")

                # 4. Word doc task producing helper .py + report.docx -> opens report.docx with OS default app, NEVER IDE
                doc_before = ar._snapshot_workspace(ws_sub)
                helper_py = ws_sub / "make_report.py"
                docx_file = ws_sub / "report.docx"
                helper_py.write_text("# gen\n", encoding="utf-8")
                docx_file.write_bytes(b"PK\x03\x04fake")

                with patch.object(ar, "open_in_ide", return_value="vscode") as m_ide, patch.object(
                    ar, "open_with_default_app", return_value=True
                ) as m_def:
                    post_doc = ar._open_post_run_result(
                        "在桌面 win_test_demo 目录生成一个名为 report.docx 的 Word 文档",
                        ws_sub,
                        doc_before,
                        started,
                        [helper_py, docx_file],
                        f"已生成 {docx_file}",
                        {},
                    )
                    m_ide.assert_not_called()
                    m_def.assert_called_once()
                    self.assertEqual(m_def.call_args.args[0].resolve(), docx_file.resolve())
                    self.assertEqual(post_doc["opened_app"], "default")
                    self.assertEqual(post_doc["opened_ide"], "")
                    self.assertIn(str(docx_file), post_doc["artifacts"])

                # 4b. Excel / PPT / PDF / Markdown / TXT / Standalone Image -> all open with OS default app, NEVER IDE
                for fname, prompt_txt in (
                    ("budget.xlsx", "在桌面 win_test_demo 目录生成一个名为 budget.xlsx 的 Excel 表格"),
                    ("deck.pptx", "在桌面 win_test_demo 目录制作一份名为 deck.pptx 的 PPT 演示文稿"),
                    ("spec.pdf", "在桌面 win_test_demo 目录生成一份名为 spec.pdf 的 PDF 报告"),
                    ("weekly.md", "在桌面 win_test_demo 目录写一份名为 weekly.md 的项目周报文档"),
                    ("notes.txt", "在桌面 win_test_demo 目录生成一个名为 notes.txt 的文本文件"),
                    ("poster.png", "在桌面 win_test_demo 目录生成一张海报图 poster.png"),
                ):
                    self.assertEqual(ar.classify_work_intent(prompt_txt), "image" if fname.endswith(".png") else "coding")
                    f_before = ar._snapshot_workspace(ws_sub)
                    target_f = ws_sub / fname
                    target_f.write_bytes(b"sample-data")
                    with patch.object(ar, "open_in_ide", return_value="vscode") as m_ide, patch.object(
                        ar, "open_with_default_app", return_value=True
                    ) as m_def:
                        post_other = ar._open_post_run_result(
                            prompt_txt,
                            ws_sub,
                            f_before,
                            started,
                            [target_f],
                            f"已生成 {target_f}",
                            {},
                        )
                        m_ide.assert_not_called()
                        m_def.assert_called_once()
                        self.assertEqual(m_def.call_args.args[0].resolve(), target_f.resolve())
                        self.assertEqual(post_other["opened_app"], "default")
                        self.assertEqual(post_other["opened_ide"], "")

                # 4c. Image router (`run_image_task`) opens edited image with OS default app (never IDE)
                from PIL import Image

                src_img = ws_sub / "origin.png"
                Image.new("RGB", (120, 80), color=(20, 120, 220)).save(src_img)
                with patch.object(ar, "open_in_ide", return_value="vscode") as m_ide, patch.object(
                    ar, "open_with_default_app", return_value=True
                ) as m_def:
                    img_res = ar.run_image_task(
                        f"把这张图片缩小一半并转为灰度转成 jpg\n[本地参考路径]\n- {src_img}",
                        {},
                        output_dir=str(ws_sub),
                    )
                    self.assertTrue(img_res["ok"])
                    self.assertEqual(Path(img_res["output_path"]).suffix.lower(), ".jpg")
                    self.assertEqual(img_res.get("opened_app"), "default")
                    m_ide.assert_not_called()
                    m_def.assert_called_once()
                    self.assertEqual(m_def.call_args.args[0].resolve(), Path(img_res["output_path"]).resolve())

                # 5. Missing VS Code / Cursor must silently skip without raising
                with patch.object(
                    ar,
                    "detect_ides",
                    return_value={
                        "vscode": {"installed": False, "cli": "", "app": ""},
                        "cursor": {"installed": False, "cli": "", "app": ""},
                    },
                ):
                    self.assertIsNone(ar.open_in_ide(proj_dir, {"coding_ide": "auto", "coding_auto_open_ide": True}))
                    self.assertIsNone(ar.open_in_ide(proj_dir, {"coding_ide": "vscode", "coding_auto_open_ide": True}))

    def test_human_verification_detection_and_auto_pause_wiring(self) -> None:
        from mydive.browser_cdp import detect_human_verification

        # Positive detections (Cloudflare, Turnstile widget, URL, response header, Chinese CAPTCHA)
        cf_title = detect_human_verification(title="Just a moment...", url="https://example.com/")
        self.assertIsNotNone(cf_title)
        assert cf_title is not None
        self.assertEqual(cf_title["provider"], "Cloudflare")

        cf_hdr = detect_human_verification(url="https://example.com/", status_code=403, headers={"cf-mitigated": "challenge"})
        self.assertIsNotNone(cf_hdr)
        assert cf_hdr is not None
        self.assertEqual(cf_hdr["provider"], "Cloudflare")

        cf_widget = detect_human_verification(url="https://example.com/", challenge_widget="Cloudflare Turnstile")
        self.assertIsNotNone(cf_widget)

        cn_body = detect_human_verification(title="安全检查", url="https://example.com/login", text="请完成以下操作，验证您是真人")
        self.assertIsNotNone(cn_body)

        # Normal long article mentioning Cloudflare must NOT false-trigger
        long_article = "这是一篇关于 Cloudflare 防护原理的技术博客。" + ("正常正文内容。" * 600) + "Verify you are human 示例。"
        self.assertIsNone(detect_human_verification(title="Cloudflare 原理解析 - 技术博客", url="https://blog.example.com/cf", text=long_article))

        # Verify loop, desktop_api, and popover UI wiring
        loop_src = (ROOT / "src" / "mydive" / "brain" / "loop.py").read_text(encoding="utf-8")
        api_src = (ROOT / "src" / "mydive" / "desktop_api.py").read_text(encoding="utf-8")
        pop_js = (ROOT / "app" / "renderer" / "popover.js").read_text(encoding="utf-8")
        qi_src = (ROOT / "src" / "mydive" / "quick_index.py").read_text(encoding="utf-8")
        self.assertIn("HUMAN_VERIFY:", loop_src)
        self.assertIn("needs_human_action", loop_src)
        self.assertIn("human_verification", api_src)
        self.assertIn("已完成验证，继续", pop_js)
        self.assertIn("root.glob(\"*.lnk\")", qi_src)


class TestV042Phase3ExtensionsAndPi(unittest.TestCase):
    def test_embedded_pi_sdk_detected_and_models_sync(self) -> None:
        from mydive.extensions import detect_extensions, find_embedded_pi, sync_pi_models_config

        pi = find_embedded_pi()
        self.assertTrue(pi["installed"], f"Embedded Pi SDK should be installed in app/node_modules: {pi}")
        self.assertTrue(pi["embedded"])
        self.assertTrue(Path(pi["cli_path"]).is_file())

        ext = detect_extensions()
        self.assertTrue(ext["runners"]["pi"]["installed"])
        self.assertTrue(ext["runners"]["pi"]["embedded"])
        self.assertIn("vscode", ext["ides"])
        self.assertIn("photoshop", ext)

        synced = sync_pi_models_config({"provider": "DeepSeek", "model": "deepseek-chat", "api_keys": {"DEEPSEEK_API_KEY": "sk-test-dummy"}})
        self.assertEqual(synced["provider"], "mydive-active")
        self.assertEqual(synced["model"], "deepseek-chat")
        self.assertTrue(Path(synced["models_json"]).is_file())

    def test_no_mouse_first_intent_routing_and_local_pillow_image_op(self) -> None:
        from PIL import Image
        from mydive.agent_runners import classify_work_intent, run_image_task

        self.assertEqual(classify_work_intent("帮我在桌面开发一个贪吃蛇网页小游戏"), "coding")
        self.assertEqual(classify_work_intent("在桌面创建一个测试目录，创建一个测试py文件"), "coding")
        self.assertEqual(classify_work_intent("在桌面生成一个 report.docx Word 文档"), "coding")
        self.assertEqual(classify_work_intent("在桌面 win_test_demo 目录生成一个名为 report.docx 的 Word 文档"), "coding")
        self.assertEqual(classify_work_intent("用 pi 在桌面目录生成报告"), "coding")
        self.assertEqual(classify_work_intent("用 Pi 帮我写一个 Python 爬虫脚本"), "coding")
        self.assertEqual(classify_work_intent("生成一张赛博朋克猫咪壁纸"), "image")
        self.assertEqual(classify_work_intent("把这张图片缩小一半并转为灰度"), "image")
        self.assertEqual(classify_work_intent("打开微信查看三兄弟今天的聊天记录"), "desktop")
        self.assertEqual(classify_work_intent("在浏览器打开百度搜索天气"), "desktop")

        with tempfile.TemporaryDirectory(prefix="mydive_img_") as td:
            src = Path(td) / "sample.png"
            Image.new("RGB", (200, 100), color=(30, 144, 255)).save(src)
            res = run_image_task("把这张图片缩小一半并转为灰度转成 jpg", {"coding_auto_open_ide": False}, input_paths=[str(src)], output_dir=td)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["engine"], "pillow")
            out_p = Path(res["output_path"])
            self.assertTrue(out_p.is_file())
            self.assertEqual(out_p.suffix.lower(), ".jpg")
            with Image.open(out_p) as im:
                self.assertEqual(im.size, (100, 50))

    def test_traditional_chinese_voice_fast_path_and_sidebar_7_tabs(self) -> None:
        from mydive.live_voice import match_direct_voice_command

        hit = match_direct_voice_command("打開百度", plat="windows")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["kind"], "browser")
        self.assertIn("baidu.com", hit["args"]["url"])

        hit_tab = match_direct_voice_command("關閉標籤頁", plat="windows")
        self.assertIsNotNone(hit_tab)
        assert hit_tab is not None
        self.assertEqual(hit_tab["lines"], ["press ctrl+w"])

        html = (ROOT / "app" / "renderer" / "settings.html").read_text(encoding="utf-8")
        # Verify 7-tab order: models -> control -> voice -> extensions -> system -> history -> about
        order = [
            'data-pane="models"',
            'data-pane="control"',
            'data-pane="voice"',
            'data-pane="extensions"',
            'data-pane="system"',
            'data-pane="history"',
            'data-pane="about"',
        ]
        positions = [html.index(tok) for tok in order]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('data-pane="mcp"', html)

        mcp_src = (ROOT / "src" / "mydive" / "mcp" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("mydive_search_files", mcp_src)

        settings_js = (ROOT / "app" / "renderer" / "settings.js").read_text(encoding="utf-8")
        self.assertNotIn("container.innerHTML", settings_js)
        for fn in (
            "function renderModels()",
            "function renderControl()",
            "function renderVoice()",
            "function renderExtensions()",
            "function renderSystem()",
            "function renderHistory(",
            "function renderAbout()",
        ):
            self.assertIn(fn, settings_js)
        self.assertIn("MyDive 桌面引擎 · 常驻并行", settings_js)
        self.assertNotIn('"builtin"]', settings_js)

        api_src = (ROOT / "src" / "mydive" / "desktop_api.py").read_text(encoding="utf-8")
        self.assertIn("has_gui_drive", api_src)

    def test_codex_oauth_scope_migration_and_pi_auth_sync(self) -> None:
        import json
        from mydive.subscriptions import SUBSCRIPTION_PRESETS, load_accounts

        self.assertEqual(SUBSCRIPTION_PRESETS["codex"]["scope"], "openid profile email offline_access")
        with tempfile.TemporaryDirectory(prefix="mydive_oauth_") as td:
            p = Path(td) / "accounts.json"
            p.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "id": "codex",
                                "kind": "codex",
                                "name": "Codex",
                                "auth_mode": "oauth",
                                "scope": "openid profile email offline_access api.connectors.read api.connectors.invoke",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            accs = load_accounts(p)
            self.assertEqual(len(accs), 1)
            self.assertEqual(accs[0].scope, "openid profile email offline_access")

        # Claude OAuth has official client_id; Google/xAI without client_id must fail fast before opening browser
        from mydive.subscriptions import oauth_login

        self.assertTrue(bool(SUBSCRIPTION_PRESETS["claude-oauth"]["client_id"]))
        with tempfile.TemporaryDirectory(prefix="mydive_oauth_guard_") as td:
            p = Path(td) / "accounts.json"
            with self.assertRaises(ValueError) as ctx:
                oauth_login("xai", open_browser=False, path=p)
            self.assertIn("Client ID", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
