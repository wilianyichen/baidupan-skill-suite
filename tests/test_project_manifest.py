"""Project plans must be complete, stable, scoped and content-bound."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bypy-enhanced/scripts"), str(ROOT)]
import bdpan_project_manifest as manifest
from bdpan_job_store import JobError


class ProjectManifestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "USERPROFILE": str(home),
            "BDPAN_STATE_KEY_FILE": "", "BYPY_CONFIG_DIR": "", "BYPY_TOKEN_FILE": ""}))
        self.root = home / "allowed"
        self.base = self.root / "project"
        self.base.mkdir(parents=True)
        self.first = self.base / "a.txt"
        self.first.write_bytes(b"abc")

    def scan(self, **kwargs):
        args = dict(local=self.base, local_root=self.root,
                    remote="/allowed/demo", cloud_root="/allowed")
        return manifest.scan(**{**args, **kwargs})

    def test_unicode_order_empty_dirs_and_duplicate_leaf_names(self):
        (self.base / "观测 数据" / "深层").mkdir(parents=True)
        (self.base / "观测 数据" / "深层" / "a.txt").write_bytes(b"d")
        (self.base / "a" / "empty").mkdir(parents=True)
        (self.base / "a" / "a.txt").write_bytes(b"ef")
        plan = self.scan()
        self.assertEqual(plan["directories"], ["a", "a/empty", "观测 数据", "观测 数据/深层"])
        expected = [("a.txt", b"abc"), ("a/a.txt", b"ef"), ("观测 数据/深层/a.txt", b"d")]
        self.assertEqual(plan["files"], [
            dict(path=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
            for name, data in expected])
        self.assertEqual(plan["bytes"], 6)
        self.assertRegex(plan["digest"], r"^[a-f0-9]{64}$")

    def test_digest_covers_scope_names_contents_and_empty_dirs_but_not_time(self):
        initial = self.scan()["digest"]
        os.utime(self.first, (1600000000, 1600000000))
        self.assertEqual(initial, self.scan()["digest"])
        self.assertNotEqual(initial, self.scan(remote="/allowed/other")["digest"])
        other = self.root / "another"
        other.mkdir()
        (other / self.first.name).write_bytes(b"abc")
        self.assertNotEqual(initial, self.scan(local=other)["digest"])
        self.first.write_bytes(b"def")
        self.assertNotEqual(initial, self.scan()["digest"])
        self.first.write_bytes(b"abc")
        (self.base / "empty").mkdir()
        self.assertNotEqual(initial, self.scan()["digest"])

    def test_strict_roots_and_descendant_path_budget(self):
        sibling = self.root.with_name("allowed-old")
        sibling.mkdir()
        (sibling / "b").write_bytes(b"x")
        for path in (self.root, sibling, "relative", self.base / "..", self.first):
            with self.subTest(path=path), self.assertRaises(JobError):
                self.scan(local=path)
        for remote in ("/", "/allowed", "/allowed-old/demo", "/allowed/../a",
                       "/allowed/.BDPAN-stage-a", "/allowed/.env", "/allowed/" + "a" * 1015):
            with self.subTest(remote=remote), self.assertRaises(JobError):
                self.scan(remote=remote)

    def test_private_or_reserved_path_fails_before_hash(self):
        for i, unsafe in enumerate((".env", ".Bdpan-stage-x", "credentials.json", "x.pem", ".git")):
            subdir = self.root / str(i)
            subdir.mkdir()
            (subdir / "valid").write_bytes(b"foo")
            (subdir / unsafe).mkdir()
            with self.subTest(unsafe=unsafe), patch.object(hashlib, "file_digest") as digest:
                with self.assertRaises(JobError):
                    self.scan(local=subdir)
                digest.assert_not_called()
        with patch.dict(os.environ, {"BYPY_TOKEN_FILE": str(self.first)}):
            with self.assertRaises(JobError):
                self.scan()

    def test_empty_file_empty_project_and_limits_refuse_partial_result(self):
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(JobError, "project_empty$"):
            self.scan(local=empty)
        extra = self.base / "b"
        extra.touch()
        with self.assertRaisesRegex(JobError, "project_empty_file"):
            self.scan()
        extra.write_bytes(b"b")
        (self.base / "c" / "d").mkdir(parents=True)
        with patch.object(manifest, "MAX_FILES", 2), patch.object(manifest, "MAX_DIRECTORIES", 2):
            self.assertEqual(self.scan()["directories"], ["c", "c/d"])
        for name, code in (("MAX_FILES", "file"), ("MAX_DIRECTORIES", "directory")):
            with patch.object(manifest, name, 1), self.assertRaisesRegex(JobError, code + "_limit"):
                self.scan()

    def test_aliases_refused_even_on_a_case_insensitive_filesystem(self):
        # Simulate aliases returned by a case-sensitive server on any OS.
        for name, alias in (("a.txt", "A.txt"), ("é", "e\u0301")):
            path = self.base / name
            path.write_bytes(b"abc")
            first = SimpleNamespace(name=name)
            with patch.object(os, "scandir") as it, self.assertRaisesRegex(JobError, "path_collision"):
                it.return_value.__enter__.return_value = [first, SimpleNamespace(name=alias)]
                self.scan()

    def test_failed_enumeration_does_not_expose_error_details_or_hash(self):
        unreadable = self.base / "nested"
        unreadable.mkdir()
        scandir = os.scandir

        def deny(path):
            if path == unreadable:
                raise PermissionError("sensitive details")
            return scandir(path)

        with patch.object(os, "scandir", deny), patch.object(hashlib, "file_digest") as digest:
            with self.assertRaisesRegex(JobError, "^project_scan_denied$"):
                self.scan()
            digest.assert_not_called()

    def test_untrusted_file_types_rejected_before_content_access(self):
        lstat = Path.lstat
        for mode, nlink, attrs in ((stat.S_IFREG, 2, 0), (stat.S_IFLNK, 1, 0),
                                   (stat.S_IFIFO, 1, 0), (stat.S_IFREG, 1, 0x400)):
            def metadata(path):
                if path == self.first:
                    return SimpleNamespace(st_mode=mode, st_nlink=nlink, st_file_attributes=attrs)
                return lstat(path)

            with self.subTest(mode=mode), patch.object(Path, "lstat", metadata), \
                    patch.object(hashlib, "file_digest") as digest:
                with self.assertRaises(JobError):
                    self.scan()
                digest.assert_not_called()

    def test_editing_earlier_file_while_hashing_next_fails_closed(self):
        second = self.base / "b.txt"
        second.write_bytes(b"xyz")
        digest = hashlib.file_digest

        def edit(handle, algorithm):
            result = digest(handle, algorithm)
            if Path(handle.name) == second:
                self.first.write_bytes(b"changed!")
            return result

        with patch.object(hashlib, "file_digest", edit), self.assertRaisesRegex(JobError, "project_changed"):
            self.scan()


if __name__ == "__main__":
    unittest.main()
