"""Codex Desktop discovery with the restricted PATH of apps launched from Dock."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import sysdeps


class MacCodexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for ctx in (patch.object(sysdeps, "IS_MAC", True), patch.object(sysdeps, "IS_WIN", False),
                    patch.object(Path, "home", return_value=self.home),
                    patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_system_app(self):
        for path in ("/Applications/Codex.app/Contents/Resources/codex",
                     "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"):
            with self.subTest(path=path), patch.object(Path, "is_file", lambda p: p == Path(path)), \
                    patch("os.access", return_value=True):
                self.assertEqual(sysdeps.find_program("codex"), str(Path(path)))
                self.assertEqual(sysdeps.find_program("claude"), "")

    def test_user_app(self):
        binary = self.home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\necho codex-test\n", encoding="utf-8")
        original = Path.is_file
        with patch.object(Path, "is_file", lambda p: self.home in p.parents and original(p)):
            if os.name == "posix":
                binary.chmod(0o600)
                self.assertEqual(sysdeps.find_program("codex"), "")
            binary.chmod(0o755)
            found = sysdeps.find_program("codex")
            self.assertEqual(found, str(binary))
            if os.name == "posix":
                self.assertEqual(subprocess.check_output([found, "--version"]).strip(), b"codex-test")
            binary.unlink()
            self.assertEqual(sysdeps.find_program("codex"), "")


if __name__ == "__main__":
    unittest.main()
