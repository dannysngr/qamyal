import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import claude_link as link
import common


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        for ctx in (patch.object(Path, "home", return_value=home),
                    patch.object(link, "kimi_home", return_value=home / ".kimi-code"),
                    patch.object(link, "find_kimi", return_value="kimi"),
                    patch.object(link, "find_program", return_value="gemini"),
                    patch.object(link, "find_claude", return_value=""),
                    patch.object(link, "find_codex", return_value=""),
                    patch.object(link, "claude_desktop_configs", return_value=[]),
                    patch.object(link, "_codex_has", return_value=False),
                    patch.object(common, "SETTINGS", home / "settings.json")):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_isolated_connections(self):
        clients = link._json_clients()
        for key, (path, _) in clients.items():
            path.parent.mkdir(parents=True)
            original = {"theme": "dark", "mcpServers": {"other": {"command": "other"}}}
            path.write_text(json.dumps(original))
            status = link.connect({}, which=[key])
            self.assertTrue(status[key])
            self.assertFalse(status["kimi" if key == "gemini" else "gemini"])
            self.assertEqual(status["config"]["mcpServers"]["qamyal"], link.entry())
            self.assertFalse(link.connect({}, False, [key])[key])
            self.assertEqual(json.loads(path.read_text()), original)

    def test_invalid_or_unrelated_config_is_preserved(self):
        path = Path.home() / "settings.json"
        for text in ("{", "[]", '{"mcpServers":{"qamyal":{"command":"other"}}}'):
            path.write_text(text)
            with self.assertRaises(ValueError):
                link._set_json_server(path, True)
            self.assertEqual(path.read_text(), text)

    def test_zoom_default_and_saved_service(self):
        s = common.load_settings()
        self.assertEqual(s["rec_service"], "zoom")
        s["rec_service"] = "teams"
        common.save_settings(s)
        self.assertEqual(common.load_settings()["rec_service"], "teams")
