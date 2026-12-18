"""Offline privacy regressions. Only synthetic credentials and temporary installs."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANARY = b"private-fixture-value-12345"


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATH", "TMP", "TEMP", "LANG"}}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="1",
                        GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0=self.root.as_posix())

    def command(self, *args, data=b"", expected=0):
        result = subprocess.run(args, input=data, cwd=self.root, env=self.env, check=False,
                                capture_output=True, timeout=30)
        self.assertNotIn(CANARY, result.stdout + result.stderr)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout


class PublicTreeTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.command("git", "init", "-q")
        (self.root / "scripts").mkdir()
        for script in ("check_public_tree.py", "release_guard.py"):
            shutil.copyfile(ROOT / "scripts" / script, self.root / "scripts" / script)
        self.stage("README.md", b"public data")

    def stage(self, name, content, mode="100644"):
        oid = self.command("git", "hash-object", "-w", "--stdin", data=content).strip().decode()
        self.command("git", "update-index", "--index-info", data=f"{mode} {oid}\t{name}\n".encode())

    def scan(self, *args, expected=0):
        return self.command(sys.executable, "-I", "-B", "scripts/check_public_tree.py", *args,
                            expected=expected)

    def test_checkout_and_inert_placeholders(self):
        (self.root / "README.md").write_bytes(b"access_token='" + CANARY + b"'")
        (self.root / "bypy.token.json").write_bytes(CANARY)
        self.stage("tests/test_auth.py", b"access_token='fake-token'")
        self.assertIn(b"0 finding", self.scan())

    def test_extended_rules_scan_entire_index_without_echoing_payload(self):
        self.stage("README.md", b"cookie = '" + CANARY + b"'")
        self.stage("docs/releases/v1.md", b"link\nhttps://pan.baidu.com/s/" + CANARY)
        self.stage("tests/example.py", b"api_secret = '" + CANARY + b"'")
        result = self.scan(expected=1)
        self.assertIn(b"3 finding", result)
        self.assertIn(b"line 2", result)

    def test_checks_non_release_paths_without_echoing_values(self):
        self.stage("tests/test_auth.py", b"refresh_token='" + CANARY + b"'")
        self.stage(".github/workflows/test.yml", b"api_key: '" + CANARY + b"'")
        self.stage("tools/notes.md", b"Cookie: BDUSS=" + CANARY)
        result = self.scan(expected=1)
        for name in (b"tests/test_auth.py", b".github/workflows/test.yml", b"tools/notes.md"):
            self.assertIn(name, result)

    def test_private_names_binary_links_and_runtime(self):
        self.stage("bypy.token.json", b"{}")
        self.stage("sample.dat", b"\0")
        self.stage("pointer", b"README.md", mode="120000")
        self.stage(".bypy_runtime/local", b"metadata")
        result = self.scan(expected=1)
        for name in (b"bypy.token.json", b"sample.dat", b"pointer", b".bypy_runtime/local"):
            self.assertIn(name, result)

    def test_rejects_revision_expressions(self):
        self.scan("--history", "HEAD:README.md", expected=2)

    def test_head_includes_removed_credentials(self):
        def commit():
            self.command("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                         "commit", "-qm", "fixture")
        self.stage("sample.py", b"access_token='" + CANARY + b"'")
        commit()
        self.stage("sample.py", b"# removed")
        commit()
        self.assertIn(b"0 finding", self.scan())
        self.assertIn(b"sample.py", self.scan("--history", "HEAD", expected=1))


class LinuxUpdateTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        if os.name == "nt":
            self.bash = Path(shutil.which("git")).resolve().parents[1] / "bin" / "bash.exe"
        else:
            self.bash = Path(shutil.which("bash") or "/bin/bash")
        if not self.bash.is_file():
            self.skipTest("Bash unavailable")
        # Use the test interpreter on Windows and POSIX. No pip, network, or real HOME.
        wrapper = self.root / "python3"
        wrapper.write_bytes(b'#!/usr/bin/env bash\nexec "$TEST_INTERPRETER" "$@"\n')
        wrapper.chmod(0o755)
        self.env.update(PATH=str(self.root) + os.pathsep + self.env["PATH"],
                        TEST_INTERPRETER=Path(sys.executable).as_posix())
        self.script = ROOT / "scripts" / "update_linux_bundle.sh"
        self.target = self.root / "tools" / "suite"
        self.old_files = ("bypy.token.json", "bypy.json", ".bypy_runtime/job",
                          ".bdpan_snapshots/snapshot", ".venv/old")
        for name in self.old_files:
            dest = self.target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(CANARY)

    def update(self, extra=None, expected=0):
        bootstrap = (
            b"from pathlib import Path\n"
            b"python = Path(__file__).resolve().parents[1] / '.venv/bin/python'\n"
            b"python.parent.mkdir(parents=True)\n"
            b"python.write_bytes(b'#!/usr/bin/env bash\\n[[ \"$2\" == \"--help\" ]]\\n')\n"
            b"python.chmod(0o755)\n"
        )
        members = {"suite/scripts/bootstrap_min_venv.py": bootstrap,
                   "suite/bypy-enhanced/scripts/bdpan_enhanced.py": b"# offline fixture"}
        with tarfile.open(self.root / "fixture.tar.gz", "w:gz") as archive:
            for name, data in members.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
            if extra:
                archive.addfile(extra)
        self.command(self.bash, "--noprofile", "--norc", self.script.as_posix(),
                     "fixture.tar.gz", "tools", "suite", expected=expected)

    def test_old_state_stays_in_backup_only(self):
        self.update()
        backups = list(self.target.parent.glob("suite.bak-*"))
        self.assertEqual(len(backups), 1)
        for name in self.old_files:
            self.assertFalse((self.target / name).exists())
            self.assertEqual((backups[0] / name).read_bytes(), CANARY)

    def test_rejects_old_credential_bundles_and_links_before_backup(self):
        link = tarfile.TarInfo("suite/alias")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        for bad in (link, tarfile.TarInfo("suite/bypy.token.json"), tarfile.TarInfo("suite/../outside")):
            self.update(bad, expected=1)
            self.assertFalse(list(self.target.parent.glob("suite.bak-*")))
            self.assertEqual((self.target / "bypy.token.json").read_bytes(), CANARY)


if __name__ == "__main__":
    unittest.main()
