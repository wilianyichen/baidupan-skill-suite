"""Offline tests, isolated Git indexes and dummy canaries only."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_guard as guard

CANARY = b"synthetic-test-value"
VERSION = "0.2.0-rc.1"
NOTE = f"docs/releases/v{VERSION}.md"


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tempdir.cleanup)
        cls.root = Path(cls.tempdir.name) / "fixture"
        cls.root.mkdir()
        cls.env = {k: v for k, v in os.environ.items()
                   if k.upper() in {"SYSTEMROOT", "WINDIR", "HOME", "PATH", "TMP", "TEMP",
                                    "USERPROFILE", "LANG", "SYSTEMDRIVE"}}
        cls.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory",
                       GIT_CONFIG_VALUE_0=cls.root.as_posix())
        cls.git("init", "-q")
        for item in ("make_release.py", "package_linux_bundle.py", "release_guard.py"):
            (cls.root / "scripts").mkdir(exist_ok=True)
            shutil.copyfile(ROOT / "scripts" / item, cls.root / "scripts" / item)
        contents = {key: b"public" for key in guard.REQUIRED}
        contents["VERSION"] = VERSION.encode()
        contents[NOTE] = b"staged notes\n"
        contents["common/__init__.py"] = b""
        contents["scripts/install_linux.sh"] = b"#!/bin/sh\n"
        cls.public = contents
        cls.write_index(contents)
        cls.initial_index = (cls.root / ".git/index").read_bytes()
        for name in ("bypy.token.json", "common/bypy.json", "scripts/.env", NOTE, "README.md"):
            path = cls.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(CANARY)

    @classmethod
    def git(cls, *args, data=b""):
        return subprocess.run(["git", *args], cwd=cls.root, input=data, env=cls.env, check=True,
                              capture_output=True, timeout=20).stdout

    @classmethod
    def write_index(cls, entries, mode="100644"):
        records = []
        objects = {}
        for name, data in entries.items():
            if data not in objects:
                objects[data] = cls.git("hash-object", "-w", "--stdin", data=data).strip().decode()
            records.append(f"{mode} {objects[data]}\t{name}\n")
        cls.git("update-index", "--index-info", data="".join(records).encode())

    def setUp(self):
        (self.root / ".git/index").write_bytes(self.initial_index)

    def run_script(self, name, output, *args, success=False):
        result = subprocess.run(
            [sys.executable, "-I", "-B", self.root / "scripts" / name,
             "--output-dir", output, *args], check=False, capture_output=True, cwd=self.root,
            timeout=30, env=self.env,
        )
        self.assertNotIn(CANARY, result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        if not success:
            self.assertFalse(output.exists() and any(output.iterdir()))

    def test_index_isolation_reproducibility_and_checksums(self):
        target = self.root / "one"
        repeat = self.root / "two"
        for output in (target, repeat):
            self.run_script("make_release.py", output, success=True)
        archive = next(target.glob("*.tar.gz"))
        self.assertEqual(archive.read_bytes(), (repeat / archive.name).read_bytes())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(next(target.glob("*.sha256")).read_text(), f"{digest}  {archive.name}\n")
        self.assertEqual(next(target.glob("*.md")).read_bytes(), self.public[NOTE])
        standalone = self.root / "standalone"
        self.run_script("package_linux_bundle.py", standalone, "--package-name", "suite", success=True)
        self.assertEqual((standalone / "suite.tar.gz").read_bytes(), archive.read_bytes())
        self.assertEqual((standalone / "suite.sha256").read_text(), f"{digest}  suite.tar.gz\n")
        with tarfile.open(archive) as tar:
            self.assertEqual(set(tar.getnames()), {"baidupan-tools/" + s for s in self.public})
            for member in tar:
                self.assertTrue(member.isfile())
                self.assertEqual(member.mtime, 0)
                self.assertEqual(member.uid, 0)
                self.assertEqual(member.uname, "")
                self.assertEqual(tar.extractfile(member).read(), self.public[member.name.split("/", 1)[1]])

    def test_removed_secret_switch_is_rejected(self):
        for name in ("make_release.py", "package_linux_bundle.py"):
            self.run_script(name, self.root / "forbidden", "--include-token")

    def test_unsafe_cli_arguments(self):
        for option, value in (("--package-name", "../escape"), ("--root-name", "C:\\test"),
                              ("--root-name", "/unsafe"), ("--package-name", "NUL.tar.gz")):
            self.run_script("package_linux_bundle.py", self.root / "unsafe", option, value)
        self.run_script("make_release.py", self.root / "bad-version", "--version", "9.9.9")

    def test_symlink_index_entry_rejected(self):
        self.write_index({"common/bdpan_alias.py": b"../bypy.token.json"}, mode="120000")
        self.run_script("make_release.py", self.root / "links")

    def test_staged_credential_filename_rejected(self):
        self.write_index({"common/xpan-cred.json": CANARY})
        self.run_script("make_release.py", self.root / "sensitive")

    def test_literal_in_approved_file_rejected(self):
        self.write_index({"common/bdpan_runtime.py": b"access_token = '" + CANARY + b"'"})
        self.run_script("make_release.py", self.root / "literal")

    def test_plaintext_in_staged_notes_rejected(self):
        self.write_index({NOTE: b"Cookie: BDUSS=" + CANARY})
        self.run_script("make_release.py", self.root / "unsafe-notes")

    def test_extended_rules_apply_to_both_packagers_including_release_notes(self):
        for path, text in (
            ("README.md", b"cookie = '" + CANARY + b"'"),
            (NOTE, b"https://pan.baidu.com/s/" + CANARY),
            ("common/bdpan_client.py", b"api_secret = '" + CANARY + b"'"),
        ):
            with self.subTest(path=path):
                self.write_index({path: text})
                for name in ("make_release.py", "package_linux_bundle.py"):
                    self.run_script(name, self.root / "extended-rules")
                self.write_index({path: self.public[path]})

    def test_packaging_requires_staged_components_even_when_present_locally(self):
        for path in ("bypy-enhanced/scripts/bdpan_extensions.py",
                     "bypy-enhanced/scripts/bdpan_xpan_share.py",
                     "baidupan-sync/scripts/bdpan_sync.py",
                     "scripts/bootstrap_min_venv.py"):
            with self.subTest(path=path):
                local = self.root / path
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(b"# exists only in checkout")
                self.git("update-index", "--force-remove", "--", path)
                for name in ("make_release.py", "package_linux_bundle.py"):
                    self.run_script(name, self.root / "missing-component")
                self.write_index({path: self.public[path]})

    def test_runtime_directory_in_index_is_rejected_outside_bundle(self):
        self.write_index({".bypy_runtime/cache": CANARY})
        for name in ("make_release.py", "package_linux_bundle.py"):
            self.run_script(name, self.root / "local-state")

    def test_nonportable_runtime_path_rejected(self):
        # Git on Windows may silently skip these names in update-index.
        with self.assertRaises(guard.ReleaseError):
            guard.bundle({"docs/guides/CON.md": b"not portable"}, "suite")

    def test_unknown_runtime_content_rejected(self):
        self.write_index({"baidupan-suite/examples/my-runtime.json": CANARY})
        self.run_script("package_linux_bundle.py", self.root / "unexpected")

    def test_output_cannot_replace_existing_file(self):
        dest = self.root / "existing"
        dest.mkdir()
        sample = dest / "bundle.tar.gz"
        sample.write_bytes(b"preserve")
        with self.assertRaises(guard.ReleaseError):
            guard.publish(dest, sample.name, b"replacement")
        self.assertEqual(sample.read_bytes(), b"preserve")
        self.assertFalse((dest / "bundle.sha256").exists())


if __name__ == "__main__":
    unittest.main()
