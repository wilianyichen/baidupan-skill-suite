"""Offline regression tests. Authorizations, replies and files are synthetic."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import secrets
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from common import bdpan_refresh as refresh
from common import bdpan_runtime as runtime
from common.bdpan_client import BaiduNetdiskClient
from common.bdpan_inventory import BaiduPanInventoryClient


def load_cli(relative):
    spec = importlib.util.spec_from_file_location("test_cli", ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    with patch.object(runtime, "configure_runtime"):
        spec.loader.exec_module(module)
    return module


class IsolatedCase(unittest.TestCase):
    def enable(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.home = self.base / "home"
        self.cwd = self.base / "project"
        self.cwd.mkdir()
        self.script = str(self.cwd / "suite" / "scripts" / "tool.py")
        self.marker = secrets.token_hex(12)
        self.enable(patch.dict(os.environ, {
            "BYPY_TOKEN_FILE": "",
            "BYPY_CONFIG_DIR": "",
            "BAIDU_XPAN_CLIENT_ID": "",
            "BAIDU_XPAN_CLIENT_SECRET": "",
        }))
        self.enable(patch.object(Path, "home", return_value=self.home))
        self.enable(patch.object(Path, "cwd", return_value=self.cwd))
        self.enable(patch.object(requests.adapters.HTTPAdapter, "send",
                                 side_effect=AssertionError("network access forbidden")))

    def fixture(self, target=None):
        path = target or runtime.default_bypy_token_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"access_token": self.marker, "refresh_token": self.marker}),
                        encoding="utf-8")
        return path

    def client(self):
        with patch.object(runtime, "configure_stdio"), patch.object(runtime, "disable_proxy_env"):
            client = BaiduNetdiskClient(self.script)
        self.addCleanup(client.close)
        return client


class PrivacyTests(IsolatedCase):
    def test_checkout_credentials_ignored_and_explicit_missing_path_does_not_fall_back(self):
        self.fixture(self.cwd / "bypy.token.json")
        self.fixture(self.cwd / "bypy.json")
        self.assertIsNone(runtime.resolve_token_file(self.script))
        self.fixture()
        os.environ["BYPY_TOKEN_FILE"] = str(self.base / "missing")
        with self.assertRaises(FileNotFoundError):
            runtime.load_access_token(self.script)

    def test_bypy_config_private_and_outside_checkout(self):
        source = self.fixture()
        config = runtime.prepare_bypy_config_dir(self.script)
        self.assertEqual(config.parent, self.home)
        native = runtime.ensure_bypy_token_file(self.script)
        for destination in (native, config / "bypy.json"):
            self.assertEqual(destination.read_bytes(), source.read_bytes())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.assertFalse(any(self.cwd.iterdir()))

    def test_refresh_updates_selected_file_only_and_never_follows_redirects(self):
        default = self.fixture()
        explicit = self.fixture(self.base / "active" / "credentials.json")
        os.environ.update(BYPY_TOKEN_FILE=str(explicit), BAIDU_XPAN_CLIENT_ID=self.marker,
                          BAIDU_XPAN_CLIENT_SECRET=self.marker)
        new = secrets.token_hex(16)
        with patch.object(requests.Session, "post") as post:
            response = post.return_value
            response.status_code = 200
            response.json.return_value = {"access_token": new, "expires_in": 2592000}
            result = refresh.refresh_and_save(self.script)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(result["_written"], [str(explicit)])
        self.assertEqual(runtime.load_access_token(self.script), new)
        self.assertEqual(json.loads(default.read_bytes())["access_token"], self.marker)
        self.assertEqual(refresh.check_status(self.script)["status"], "ok")
        self.assertFalse(any(self.cwd.iterdir()))
        self.assertFalse(runtime.default_bypy_native_token_path().exists())

    def test_missing_client_credentials_fail_before_network(self):
        self.fixture()
        with patch.object(requests.Session, "post") as post:
            with self.assertRaisesRegex(RuntimeError, "BAIDU_XPAN_CLIENT_ID"):
                refresh.refresh_and_save(self.script)
            post.assert_not_called()

    def test_invalid_oauth_replies_do_not_leak_or_overwrite(self):
        selected = self.fixture()
        before = selected.read_bytes()
        os.environ.update(BAIDU_XPAN_CLIENT_ID=self.marker, BAIDU_XPAN_CLIENT_SECRET=self.marker)
        with patch.object(requests.Session, "post") as post:
            post.return_value.status_code = 200
            for result in ({"error": "invalid", "error_description": self.marker},
                           {"access_token": self.marker, "expires_in": self.marker},
                           {"access_token": ""}, [self.marker]):
                post.return_value.json.return_value = result
                with self.assertRaises(RuntimeError) as failure:
                    refresh.refresh_and_save(self.script)
                self.assertNotIn(self.marker, str(failure.exception))
                self.assertEqual(selected.read_bytes(), before)

    def test_failed_atomic_replace_leaves_original_and_no_temporary_copy(self):
        selected = self.fixture()
        before = selected.read_bytes()
        with (
            patch.object(runtime.os, "replace", side_effect=OSError(self.marker)),
            self.assertRaises(RuntimeError) as failure,
        ):
            refresh.save_token(self.script, self.marker, self.marker)
        self.assertNotIn(self.marker, str(failure.exception))
        self.assertEqual(selected.read_bytes(), before)
        self.assertEqual(list(selected.parent.iterdir()), [selected])

    def test_request_and_payload_errors_show_status_without_secrets(self):
        self.fixture()
        client = self.client()
        exc = requests.HTTPError(f"https://example.invalid/?access_token={self.marker}",
                                 response=Mock(status_code=403))
        with (
            patch.object(client.session, "get", side_effect=exc),
            self.assertRaisesRegex(RuntimeError, "HTTP 403") as failure,
        ):
            client.list_dir("/")
        self.assertTrue(failure.exception.__suppress_context__)
        self.assertNotIn(self.marker, str(failure.exception))
        with (
            patch.object(client, "request_json", return_value={"errno": -6, "url": self.marker}),
            self.assertRaisesRegex(RuntimeError, "errno=-6") as failure,
        ):
            client.list_dir("/")
        self.assertNotIn(self.marker, str(failure.exception))

    def test_manifest_failure_log_does_not_copy_request_details(self):
        self.fixture()
        cli = load_cli("baidupan-apply/scripts/bdpan_apply.py")
        manifest = {"actions": [{"action": "mkdir_remote", "target": "/test"}]}
        with patch.object(cli, "RemoteMutator") as mutator:
            mutator.return_value.ensure_remote_dir.side_effect = requests.ConnectionError(self.marker)
            log = cli.execute_manifest(manifest)
        self.assertEqual(log["results"][0]["status"], "failed")
        self.assertNotIn(self.marker, json.dumps(log))

    def test_staged_move_fails_closed_and_explicitly_forbids_overwrite(self):
        cli = load_cli("baidupan-apply/scripts/bdpan_apply.py")
        mutator = cli.RemoteMutator(self.marker)
        src, dst = "/stage/temp", "/final/sample"
        with patch.object(mutator.session, "post") as post, patch.object(mutator.session, "close") as close:
            try:
                for code, expected in ((0, "moved"), (-8, "conflict"), (-1, "failed")):
                    post.return_value.json.return_value = {
                        "errno": 0, "info": [{"errno": code, "path": src}], "payload": self.marker,
                    }
                    outcome = mutator.move_remote_no_overwrite(src, dst)
                    self.assertEqual(outcome["status"], expected)
                    self.assertNotIn(self.marker, str(outcome))
                body = post.call_args.kwargs["data"]
                self.assertEqual(body["ondup"], "fail")
                self.assertEqual(json.loads(body["filelist"]),
                                 [{"path": src, "dest": "/final", "newname": "sample"}])
                for reply in ({"errno": 0}, {"errno": 0, "info": [{"errno": 0, "path": "/other"}]},
                              {"errno": 0, "info": [{"errno": False, "path": dst}]}, {"errno": self.marker}):
                    post.return_value.json.return_value = reply
                    with self.assertRaises(RuntimeError) as failure:
                        mutator.move_remote_no_overwrite(src, dst)
                    self.assertNotIn(self.marker, str(failure.exception))
                post.side_effect = requests.ConnectionError(self.marker)
                with self.assertRaises(RuntimeError) as failure:
                    mutator.move_remote_no_overwrite(src, dst)
                self.assertNotIn(self.marker, str(failure.exception))
            finally:
                mutator.close()
            close.assert_called_once()

    def test_cli_success_and_failure_never_dump_responses(self):
        cli = load_cli("bypy-enhanced/scripts/bdpan_enhanced.py")
        args = SimpleNamespace(path="/sample", yes=True)
        with patch.object(cli, "BaiduNetdiskClient") as client, redirect_stdout(io.StringIO()) as out:
            client.return_value.delete.return_value = {"errno": 0, "dlink": self.marker}
            self.assertEqual(cli.cmd_delete(args), 0)
            client.return_value.delete.side_effect = RuntimeError(self.marker)
            self.assertEqual(cli.cmd_delete(args), 1)
        self.assertNotIn(self.marker, out.getvalue())

    def test_extension_dispatch_does_not_require_credentials(self):
        cli = load_cli("bypy-enhanced/scripts/bdpan_enhanced.py")
        extension = Mock()
        extension.main.return_value = 7
        with patch.dict(sys.modules, {"bdpan_extensions": extension}), \
                patch.object(sys, "argv", ["tool", "version"]), patch.object(sys, "path", sys.path.copy()):
            self.assertEqual(cli.main(), 7)
        extension.main.assert_called_once_with(["version"], cli.list_files, cli.get_token)

    def test_inventory_and_old_wrapper_suppress_sdk_diagnostics(self):
        client = BaiduPanInventoryClient(self.marker)
        with (
            patch.object(requests.Session, "get", side_effect=requests.HTTPError(self.marker)),
            self.assertRaises(RuntimeError) as failure,
        ):
            client.list_dir("/")
        self.assertNotIn(self.marker, str(failure.exception))

        def noisy_failure():
            print(self.marker)
            print(self.marker, file=sys.stderr)
            raise requests.HTTPError(self.marker)

        self.fixture()
        cli = load_cli("bypy-baidu-netdisk/scripts/bypy_cmd.py")
        bypy = Mock()
        bypy.return_value.info.side_effect = noisy_failure
        output = io.StringIO()
        with (
            patch.object(cli, "load_bypy", return_value=bypy), patch.object(sys, "argv", ["tool", "info"]),
            redirect_stdout(output), redirect_stderr(output), self.assertRaises(SystemExit),
        ):
            cli.main()
        self.assertNotIn(self.marker, output.getvalue())
        self.assertIn("HTTPError", output.getvalue())
        self.assertEqual(Path(bypy.call_args.kwargs["configdir"]).parent, self.home)
        self.assertFalse(any(self.cwd.iterdir()))

    def test_bypy_structured_list_does_not_use_status_as_json(self):
        client = Mock(file_list=["D\t0\tsubdir", "F\t7\tdata.bin"])
        client.list.return_value = 0
        self.assertEqual(runtime.bypy_files(client, "/"), [
            {"name": "subdir", "size": 0, "isdir": True},
            {"name": "data.bin", "size": 7, "isdir": False},
        ])

    def test_cli_requires_remote_upload_path_and_restricts_batch_paths(self):
        cli = load_cli("bypy-enhanced/scripts/bdpan_enhanced.py")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["upload", "local.bin"])
        for path in ("../file", "sub/../file", "C:/file", "/file", "disk:stream"):
            with self.assertRaises(ValueError):
                cli._download_target(self.base, path)


class DownloadTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fixture()
        self.file = self.base / "file"
        self.api = self.client()
        self.api.get_entry = Mock(return_value={"type": "file", "size": 2})
        self.api.session.get = MagicMock()
        self.response = self.api.session.get.return_value.__enter__.return_value

    def test_existing_file_is_not_a_trusted_resume_checkpoint(self):
        for data in (b"a", b"bc", b"def"):
            self.file.write_bytes(data)
            for resume in (False, True):
                with self.assertRaises(RuntimeError):
                    self.api.download_file("/file", self.file, resume=resume)
                self.assertEqual(self.file.read_bytes(), data)
        self.api.session.get.assert_not_called()

    def test_concurrent_new_file_wins(self):
        def chunks(**kwargs):
            self.file.write_bytes(b"competitor")
            yield b"ab"

        self.response.iter_content.side_effect = chunks
        with self.assertRaises(FileExistsError):
            self.api.download_file("/file", self.file)
        self.assertEqual(self.file.read_bytes(), b"competitor")

    def test_only_complete_download_is_published(self):
        self.response.iter_content.return_value = [b"a"]
        with self.assertRaises(RuntimeError):
            self.api.download_file("/file", self.file)
        self.assertFalse(self.file.exists())
        self.response.iter_content.return_value = [b"a", b"b"]
        self.api.download_file("/file", self.file)
        self.assertEqual(self.file.read_bytes(), b"ab")
        self.assertEqual(set(self.base.iterdir()), {self.home, self.cwd, self.file})


class UploadTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fixture()
        self.file = self.base / "sample.bin"
        self.file.write_bytes(b"abcdefg")
        os.utime(self.file, (1600000001, 1600000001))
        self.source_md5 = [hashlib.md5(b).hexdigest() for b in (b"abc", b"def", b"g")]
        self.api = self.client()
        self.api.list_dir = Mock(return_value=[])
        self.api.session.post = MagicMock()

    def prepare(self, indices):
        self.api.request_json = Mock(side_effect=[
            {"errno": 0, "return_type": 1, "uploadid": self.marker, "block_list": indices},
            {"errno": 0, "fs_id": 123, "size": 7, "path": "/file"},
        ])

    def upload(self):
        return self.api.upload_file(self.file, "/file", chunk_size=3)

    def test_transfer_requested_blocks_and_merge_in_file_order_preserving_mtime(self):
        self.prepare([2, 0])
        receipts = [self.source_md5[i] for i in (2, 0)]
        self.api.session.post.return_value.json.side_effect = [
            {"md5": value.upper()} for value in receipts
        ]
        self.upload()
        begin, end = [call.kwargs["data"] for call in self.api.request_json.call_args_list]
        self.assertEqual(json.loads(begin["block_list"]), self.source_md5)
        self.assertEqual(json.loads(end["block_list"]), self.source_md5)
        # An exFAT volume can round the timestamp requested via os.utime.
        self.assertEqual(begin["local_mtime"], str(self.file.stat().st_mtime_ns // 1_000_000_000))
        self.assertEqual(end["local_mtime"], begin["local_mtime"])
        self.assertEqual((begin["rtype"], end["rtype"]), ("0", "0"))
        calls = self.api.session.post.call_args_list
        self.assertEqual([call.kwargs["files"]["file"][1] for call in calls], [b"g", b"abc"])

    def test_remote_conflict_never_reaches_precreate(self):
        self.prepare([0])
        self.api.ensure_dir = Mock()
        self.api.list_dir.return_value = [{"server_filename": "file", "path": "/a/file", "size": 7}]
        with self.assertRaisesRegex(RuntimeError, "已存在"):
            self.api.upload_file(self.file, "/a/file")
        self.api.list_dir.assert_called_once_with("/a")
        self.api.request_json.assert_not_called()
        self.api.session.post.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "目标路径"):
            self.api.upload_file(self.file, "")

    def test_bad_receipts_never_trigger_create_or_leak_payload(self):
        for invalid in ({"md5": self.marker}, {"errno": 0}, {"md5": self.source_md5[0], "errno": 1},
                        {"md5": self.source_md5[0], "error_code": 2}, None):
            self.prepare([0])
            self.api.session.post.return_value.json.return_value = invalid
            with self.assertRaises(RuntimeError) as failure:
                self.upload()
            self.assertNotIn(self.marker, str(failure.exception))
            self.assertEqual(self.api.request_json.call_count, 1)

    def test_bad_indices_rejected_before_upload(self):
        for bad in ([3], [-1], [0, 0], [True], ["1"], None):
            self.prepare(bad)
            with self.assertRaises(RuntimeError):
                self.upload()
            self.api.session.post.assert_not_called()
            self.assertEqual(self.api.request_json.call_count, 1)

    def test_changed_file_stops_before_create(self):
        self.prepare([0])
        def change():
            self.file.write_bytes(b"changed input")
            return {"md5": self.source_md5[0]}
        self.api.session.post.return_value.json.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "本地文件"):
            self.upload()
        self.assertEqual(self.api.request_json.call_count, 1)

    def test_rapid_upload_requires_existing_object_with_matching_path_and_size(self):
        self.api.request_json = Mock(return_value={"errno": 0, "return_type": 2})
        match = {"type": "file", "path": "/file", "size": 7, "raw": {"fs_id": 123}}
        self.api.get_entry = Mock(return_value=match)
        self.assertEqual(self.upload()["return_type"], 2)
        for entry in (None, {**match, "path": "/other"}, {**match, "size": 5}, {**match, "raw": {}}):
            self.api.get_entry.return_value = entry
            with self.assertRaises(RuntimeError):
                self.upload()
        self.api.session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
