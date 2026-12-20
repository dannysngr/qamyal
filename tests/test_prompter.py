"""Offline checks for live hints. Never read real meetings or send requests."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common
import editor
import prompter
import server


class PrompterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.object(common, "SETTINGS", root / "settings.json"))
        self.enterContext(patch.object(prompter, "TASKS_STATE", root / "tasks.json"))
        self.enterContext(patch.object(prompter, "projects_block", return_value="- Маяк"))
        self.enterContext(patch.object(prompter.threading.Thread, "start"))
        jobs = []
        for project, date in [("Маяк", "пятницу"), ("Чужой", "субботу")]:
            folder = root / project
            (folder / "черновики").mkdir(parents=True)
            jobs.append((folder, {"status": "done", "project": project, "id": project}))
            common.write_json(folder / "черновики" / "итог.json", {
                "title": project, "summary": ["Подготовка запуска"],
                "turns": [{"text": f"Испытания двигателя проведём в {date}."}]})
        self.enterContext(patch.object(prompter, "list_jobs", return_value=jobs))
        self.claude = self.enterContext(patch.object(prompter, "ask_claude"))
        self.other = self.enterContext(patch.object(editor, "ask_text"))
        self.live = SimpleNamespace(segments=[])
        self.question = {"t": 42, "text": "Когда испытания двигателя?"}
        self.answers = ['{"project":"Маяк"}', '{"hints":[{"q":"Испытания?","a":"В пятницу"}]}']

    def test_all_editors(self):
        for mode in sorted(editor.EDITORS - {"none"}):
            with self.subTest(mode=mode):
                server.apply_settings({"editor": mode, "prompter": True})
                self.live.segments = [self.question]
                p = prompter.Prompter(self.live)
                self.claude.reset_mock()
                self.other.reset_mock()
                target = self.claude if mode == "claude" else self.other
                target.side_effect = self.answers
                p._tick()
                self.assertEqual(p.hints[0]["a"], "В пятницу")
                self.assertEqual(p.project, "Маяк")
                self.assertEqual(target.call_count, 2)
                self.assertIn("Подготовка запуска", target.call_args.args[1])
                if mode == "claude":
                    self.other.assert_not_called()
                    self.assertTrue(target.call_args.kwargs["tools"])
                else:
                    self.claude.assert_not_called()
                    self.assertTrue(all(c.args[2]["editor"] == mode for c in target.call_args_list))
                    self.assertIn("пятницу", target.call_args.args[1])
                    self.assertNotIn("субботу", target.call_args.args[1])

    def test_off_switch_and_stop(self):
        server.apply_settings({"editor": "none", "prompter": True})
        p = prompter.Prompter(self.live)
        self.live.segments.append(self.question)
        p._tick()
        self.assertIsNone(p.status())
        server.apply_settings({"editor": "groq", "prompter": False})
        p._tick()
        self.other.assert_not_called()
        server.apply_settings({"prompter": True})
        p._tick()
        self.live.segments.append({"t": 55, "text": "PRIVATE"})
        p._tick()
        server.apply_settings({"editor": "codex"})
        p._tick()
        self.live.segments.append(self.question)
        self.other.side_effect = self.answers
        p._tick()
        self.assertEqual(len(p.hints), 1)
        for call in self.other.call_args_list:
            self.assertNotIn("PRIVATE", call.args[1])
        self.assertEqual(self.other.call_count, 2)
        server.apply_settings({"prompter": False})
        p._tick()
        self.assertIsNone(p.status())
        self.claude.assert_not_called()

    def test_change_during_request(self):
        server.apply_settings({"editor": "codex", "prompter": True})
        self.live.segments.append(self.question)
        p = prompter.Prompter(self.live)
        def switch(*args):
            server.apply_settings({"editor": "gemini"})
            return self.answers[0]
        self.other.side_effect = switch
        p._tick()
        p._tick()
        self.assertFalse(p.hints)
        self.assertEqual(self.other.call_count, 1)

    def test_legacy_setting(self):
        common.save_settings({"editor": "codex", "prompter": True})
        self.assertFalse(prompter.available())
        server.apply_settings({"prompter": True})
        self.assertTrue(prompter.available())
        server.apply_settings({"editor": "openai"})
        self.assertTrue(prompter.available())
        common.save_settings({"editor": "claude", "prompter": True})
        self.assertTrue(prompter.available())


if __name__ == "__main__":
    unittest.main()
