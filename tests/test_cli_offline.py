"""Help must be accessible without loading credentials or contacting a service."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class HelpTests(unittest.TestCase):
    def test_help_without_authorization(self):
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, HOME=folder, USERPROFILE=folder,
                       BYPY_TOKEN_FILE=str(Path(folder) / "absent"))
            for name in ("bdpan", "bypy_cmd", "bypy_tree"):
                with self.subTest(cli=name):
                    script = ROOT / "bypy-baidu-netdisk/scripts" / (name + ".py")
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", "-X", "utf8", script, "--help"],
                        env=env, cwd=folder, timeout=30, capture_output=True)
                    self.assertEqual(result.returncode, 0)
                    self.assertTrue(result.stdout)
                    self.assertFalse(result.stderr)
                    self.assertFalse(list(Path(folder).iterdir()))
