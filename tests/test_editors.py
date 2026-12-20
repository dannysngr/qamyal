"""Offline regression tests for provider selection and retries."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common
import editor
import server


class EditorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(common, "SETTINGS", self.root / "settings.json"))
        self.enterContext(patch.dict(os.environ, {"MOONSHOT_API_KEY": "", "DEEPSEEK_API_KEY": ""}))

    @patch("translate.ClaudeStream")
    @patch("translate.translate", return_value=["ok"])
    def test_live_switch(self, translate, stream):
        from translate import PhraseTranslator
        server.apply_settings({"editor": "claude"})
        live = PhraseTranslator("en")
        server.apply_settings({"editor": "codex"})
        self.assertEqual(live("test"), "ok")
        stream.return_value.close.assert_called_once()
        stream.return_value.ask.assert_not_called()
        server.apply_settings({"editor": "claude"})
        live("test")
        stream.return_value.ask.assert_called_once_with("test")

    @patch("editor.find_kimi", return_value="kimi")
    @patch("editor.kimi_model", return_value="kimi-code/k3")
    @patch("editor.subprocess.run")
    def test_kimi_subscription(self, run, *_):
        def answer(cmd, **kwargs):
            self.assertNotIn("test transcript", " ".join(cmd))
            agent = Path(cmd[cmd.index("--agent-file") + 1]).read_text(encoding="utf-8")
            self.assertIn("tools: []", agent)
            self.assertIn("test transcript", agent)
            self.assertNotIn("${base_prompt}", agent)
            self.assertIn("kimi-code/k3", cmd)
            return editor.subprocess.CompletedProcess(cmd, 0,
                b'{"role":"meta"}\n{"role":"assistant","content":[{"type":"text","text":"ok"}]}')
        run.side_effect = answer
        s = server.apply_settings({"editor": "kimi_code", "kimi_key": "ignored"})["settings"]
        self.assertEqual(editor.ask_text("system", "test transcript ${base_prompt}", s), "ok")
        self.assertEqual(server.apply_settings({"editor": "codex"})["settings"]["kimi_connection"], "kimi_code")
        self.assertIs(editor.caller({"editor": "kimi"}), editor.call_openai)

    def test_kimi_plan_denied(self):
        log = self.root / "sessions/wd_qamyal-test_123/session_1/agents/main/wire.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"type": "turn.ended", "error": {"details": {"statusCode": 403},
                       "message": "Your current subscription does not have access"}}))
        with patch.object(editor, "kimi_home", return_value=self.root):
            self.assertIn("тариф", editor.kimi_failure(Path("qamyal-test")))
            self.assertEqual(editor.kimi_failure(Path("qamyal-other")), "")

    @patch("editor.urllib.request.build_opener")
    def test_free_models(self, build):
        endpoints = {
            "gemini": ("generativelanguage.googleapis.com/v1beta/openai", "gemini-3.1-flash-lite"),
            "groq": ("api.groq.com/openai/v1", "openai/gpt-oss-20b"),
            "openrouter": ("openrouter.ai/api/v1", "openrouter/free"),
        }
        for pid, (url, model) in endpoints.items():
            secret = "secret-" + pid
            result = server.apply_settings({"editor": pid, pid + "_key": secret})
            self.assertNotIn(secret, json.dumps(result))
            build.return_value.open.return_value = io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}')
            with patch.object(server, "body", return_value={"provider": pid}):
                self.assertTrue(server.provider_check()["ok"])
            req = build.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://" + url + "/chat/completions")
            self.assertEqual(req.get_header("Authorization"), "Bearer " + secret)
            data = json.loads(req.data)
            self.assertEqual(data["model"], model)
            self.assertEqual(data["messages"][-1]["content"], "Connection test")
            with self.assertRaises(server.bottle.HTTPError):
                server.apply_settings({pid + "_model": "paid-model"})
            with self.assertRaises(editor.EditorError):
                editor.ask_text("", "", {"editor": pid, pid + "_key": secret, pid + "_model": "paid-model"})
        self.assertEqual(build.return_value.open.call_count, 3)

    def test_select_and_remove(self):
        common.save_settings({"editor": "claude", "claude_pending": True})
        for mode in ("codex", "kimi", "deepseek", "none", "openai", "claude"):
            result = server.apply_settings({"editor": mode, "kimi_key": "test-secret"})
            self.assertNotIn("test-secret", json.dumps(result))
            self.assertEqual(common.load_settings()["editor"], mode)
            self.assertNotIn("claude_pending", common.load_settings())
        server.apply_settings({"kimi_key": ""})
        self.assertNotIn("kimi_key", common.load_settings())
        with self.assertRaises(server.bottle.HTTPError):
            server.apply_settings({"editor": "unknown"})
        with self.assertRaises(editor.EditorError):
            editor.caller({"editor": "unknown"})

    def test_retry(self):
        server.apply_settings({"editor": "codex"})
        with patch.object(server, "job_or_404", return_value=self.root), patch.object(server, "ensure_worker"):
            for done, expected in [([], "codex"), (["edit"], "claude")]:
                common.write_job(self.root, {"status": "error", "editor": "claude", "done": done})
                server.job_action("test", "retry")
                self.assertEqual(common.read_job(self.root)["editor"], expected)

    @patch("editor.urllib.request.build_opener")
    def test_separate_providers(self, build):
        settings = dict(common.DEFAULT_SETTINGS, kimi_key="first", deepseek_key="second", kimi_model="custom")
        for mode, host, token in [("kimi", "api.moonshot.ai", "Bearer first"),
                                  ("deepseek", "api.deepseek.com", "Bearer second"),
                                  ("openai", "localhost:11434", None)]:
            settings["editor"] = mode
            build.return_value.open.return_value = io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
            self.assertEqual(editor.ask_text("system", "test", settings), "ok")
            req = build.return_value.open.call_args.args[0]
            self.assertEqual(req.host, host)
            self.assertEqual(req.get_header("Authorization"), token)
            if mode == "kimi":
                self.assertEqual(json.loads(req.data)["model"], "custom")

    @patch("editor.urllib.request.build_opener")
    def test_errors(self, build):
        with self.assertRaisesRegex(editor.EditorError, "MOONSHOT_API_KEY"):
            editor.ask_text("", "", {"editor": "kimi"})
        build.assert_not_called()
        os.environ["MOONSHOT_API_KEY"] = "mock"
        build.return_value.open.side_effect = HTTPError("url", 401, "unauthorized", {}, None)
        with self.assertRaisesRegex(editor.EditorError, "401"):
            editor.ask_text("", "", {"editor": "kimi"})

    @patch("editor.summary_prompt", return_value="test")
    @patch("editor.read_glossary", return_value="")
    @patch("editor.ask_json", return_value={})
    def test_cache(self, ask, *_):
        for mode in ("codex", "kimi", "kimi"):
            editor.edit(self.root, "test", [], [], dict(common.DEFAULT_SETTINGS, editor=mode), lambda _: None)
        self.assertEqual(ask.call_count, 2)

    @patch("editor.find_codex", return_value="codex")
    @patch("editor.subprocess.run")
    def test_codex(self, run, _):
        def answer(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
            self.assertIn("--ephemeral", cmd)
            self.assertIn("read-only", cmd)
            return editor.subprocess.CompletedProcess(cmd, 0)
        run.side_effect = answer
        with patch.object(editor, "APP", self.root):
            self.assertEqual(editor.ask_text("", "test", {"editor": "codex"}), "ok")


if __name__ == "__main__":
    unittest.main()
