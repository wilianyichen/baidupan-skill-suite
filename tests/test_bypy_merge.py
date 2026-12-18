"""Exercise the pinned ByPy library up to its transport boundary, offline."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from common import bdpan_runtime


class NewCopyTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "copy_cli", ROOT / "bypy-baidu-netdisk/scripts/bypy_cmd.py")
        self.cli = importlib.util.module_from_spec(spec)
        with patch.object(bdpan_runtime, "configure_runtime"):
            spec.loader.exec_module(self.cli)

    def test_upstream_replay_and_guarded_replay(self):
        # A fully sent two-slice upload resumes directly at createsuperfile.
        # Avoid the constructor: it can try to authenticate on a fresh host.
        base = self.cli.load_bypy()
        guarded = self.cli.new_copy_uploader(base)
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "sample.bin"
            file.write_bytes(b"abcdef")
            pieces = [hashlib.md5(p).hexdigest() for p in (b"abc", b"def")]
            progress = Path(folder) / "progress.json"
            progress.write_text(json.dumps({str(file): [3, pieces]}), encoding="utf8")
            for cls, expected in ((base, "overwrite"), (guarded, "newcopy")):
                with self.subTest(expected=expected):
                    obj = object.__new__(cls)
                    obj._slice_size = 3
                    obj._current_file = str(file)
                    obj._current_file_size = file.stat().st_size
                    obj._progresspath = str(progress)
                    obj.pd = Mock()
                    obj._delete_progress_entry = Mock()
                    obj._upload_slice = Mock(side_effect=AssertionError("unexpected slice"))
                    obj._post = Mock(return_value=0)
                    with contextlib.redirect_stdout(io.StringIO()):
                        result = obj._upload_file_slices(str(file), "/apps/bypy/sample.bin", "newcopy")
                    self.assertEqual(result, 0)
                    obj._post.assert_called_once()
                    params = obj._post.call_args.args[1]
                    self.assertEqual(params["method"], "createsuperfile")
                    self.assertEqual(params["ondup"], expected)

    def test_wrapper_chooses_guard_only_for_upload(self):
        class Client:
            _combine_file = Mock()
            upload = Mock(return_value=0)

            def __init__(self, **kw):
                self.options = kw

        with (patch.object(self.cli, "load_bypy", return_value=Client),
              patch.object(self.cli, "prepare_bypy_token", return_value="synthetic"),
              patch.object(self.cli, "new_copy_uploader", wraps=self.cli.new_copy_uploader) as guard,
              patch.object(sys, "argv", ["tool", "upload", "local", "/dest"]),
              contextlib.redirect_stdout(io.StringIO())):
            self.cli.main()
        guard.assert_called_once_with(Client)
        Client.upload.assert_called_once_with("local", "/dest", ondup="newcopy")

    def test_unknown_merge_interface_fails_closed(self):
        with self.assertRaises(RuntimeError):
            self.cli.new_copy_uploader(object)
