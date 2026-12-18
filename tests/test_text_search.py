"""Search is exercised with synthetic pages, metadata responses and byte streams."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import secrets
import sys
import unittest
from unittest.mock import Mock, call, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bypy-enhanced" / "scripts"))
import bdpan_text_search as search


def row(name, fid=1, size=1, folder=False):
    return dict(path="/docs/" + name, fs_id=fid, size=size, isdir=int(folder),
                server_filename=name.rsplit("/", 1)[-1])


def page(*items, more=0):
    return dict(errno=0, list=list(items), has_more=more)


class SearchTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(requests.Session, "request", side_effect=AssertionError("network"))
        self.network = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network.assert_not_called)
        self.token = secrets.token_hex(12)
        self.credential = Mock(return_value=self.token)
        self.pager = Mock(return_value=page(row("a.txt")))
        self.parser = argparse.ArgumentParser()
        search.add_arguments(self.parser)
        self.data = {"a.txt": b"x"}

        def read(session, item, token):
            self.assertEqual(token, self.token)
            self.assertFalse(session.trust_env)
            return self.data[item["server_filename"]]

        mock_read = patch.object(search, "_read", side_effect=read)
        self.read = mock_read.start()
        self.addCleanup(mock_read.stop)

    def execute(self, *flags, root="/docs", key="x"):
        args = self.parser.parse_args([root, key, *flags])
        return search.run(args, self.pager, self.credential)

    def test_local_rejection_before_credentials_or_listing(self):
        for root in ("/", "docs", "/docs/", "/r/../docs", "/%2e", "/a\\b", "/\u202e"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                self.execute(root=root)
        for key in (" ", "", "a\nb", "z" * 129):
            with self.subTest(length=len(key)), self.assertRaises(ValueError):
                self.execute(key=key)
        for name, (_, ceiling) in search._BUDGETS.items():
            for number in (0, ceiling + 1):
                with self.subTest(flag=name, number=number), self.assertRaises(ValueError):
                    self.execute("--" + name.replace("_", "-"), str(number))
        self.credential.assert_not_called()
        self.pager.assert_not_called()
        self.read.assert_not_called()

    def test_recursive_exact_match_and_privacy(self):
        raw = ("\ufefffirst\r\n前文.* " + self.token + "\n.*").encode()
        self.data["样本.MD"] = raw
        self.pager.side_effect = [
            page(dict(row("d", folder=True), dlink=self.token), more=1),
            page(row("a.txt", 2)), page(row("d/样本.MD", 3, len(raw))),
        ]
        result = self.execute("--recursive", key=".*")
        self.assertTrue(result["complete"])
        self.assertEqual(result["matches"], [dict(relative_path="d/样本.MD", line=2, column=3)])
        self.assertTrue(result["untrusted_paths"])
        self.assertEqual(result["stats"]["downloaded_bytes"], 1 + len(raw))
        self.assertEqual(self.pager.call_args_list, [
            call("/docs", 0, 100), call("/docs", 1, 100), call("/docs/d", 0, 100)])
        output = json.dumps(result, ensure_ascii=False)
        for secret in (self.token, "前文", ".*", "/docs", "dlink", "fs_id"):
            self.assertNotIn(secret, output)

    def test_literal_miss_in_immediate_directory(self):
        self.pager.return_value = page(row("a.txt"), row("nested", 2, folder=True))
        result = self.execute(key="X")
        self.assertTrue(result["complete"])
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["stats"]["scanned_files"], 1)
        self.pager.assert_called_once()

    def test_bad_page_rejected_before_reading(self):
        for bad in (
            page(dict(row("other.txt"), path="/other/other.txt")),
            page(row("d/nested.txt")), page(row("a.txt"), row("b.txt")),
            page(row("a.txt"), row("A.txt", 2)), page(row("a.txt", 0)),
            page(row(self.token + ".txt")), page(row("a.txt"), row("a.txt", 2)),
            page(row("a.txt"), more=2), page(more=1), {"list": None},
            dict(page(row("a.txt")), error_code=1), page(dict(row("a.txt"), errno=-1)),
            dict(page(row("a.txt")), hasmore=1), {"list": []}, page(more=None),
        ):
            self.pager.return_value = bad
            with self.assertRaises(ValueError) as exc:
                self.execute()
            self.assertNotIn(self.token, str(exc.exception))
        self.read.assert_not_called()

    def test_limit_is_not_merely_an_output_slice(self):
        for flag, reason in (("--max-files", "file_budget"), ("--limit", "result_budget"),
                             ("--max-entries", "entry_budget")):
            with self.subTest(flag=flag):
                self.pager.reset_mock()
                self.read.reset_mock()
                self.pager.return_value = page(row("a.txt"), more=1)
                result = self.execute(flag, "1")
                self.assertFalse(result["complete"])
                self.assertEqual(result["reason_counts"], {reason: 1})
                self.pager.assert_called_once_with("/docs", 0, 1 if flag == "--max-entries" else 100)
                self.read.assert_called_once()
        self.pager.return_value = page(row("a.txt"))
        self.assertTrue(self.execute("--limit", "1")["complete"])

    def test_directories_and_page_budgets(self):
        self.pager.return_value = page(row("d", folder=True))
        result = self.execute("--recursive", "--max-dirs", "1")
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason_counts"], {"directory_budget": 1})
        self.pager.assert_called_once()
        self.pager.side_effect = lambda p, start, n: page(row(str(start), start + 1, folder=True), more=1)
        result = self.execute("--max-entries", "500")
        self.assertFalse(result["complete"])
        self.assertEqual(result["stats"]["pages"], 200)
        self.assertEqual(result["reason_counts"], {"page_budget": 1})
        self.read.assert_not_called()

    def test_skipped_files_leave_budget_for_smaller_docs(self):
        self.pager.return_value = page(row("big.txt", 2, 2), row("a.txt"),
                                      row("huge.txt", 3, (4 << 20) + 1), row("image.jpg", 4))
        result = self.execute("--max-bytes", "1")
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason_counts"], {
            "byte_budget": 1, "file_too_large": 1, "unsupported_format": 1})
        self.assertEqual(result["stats"]["reserved_bytes"], 1)
        self.assertEqual(len(result["matches"]), 1)
        self.read.assert_called_once()

    def test_error_does_not_leak_and_stops_downloads(self):
        self.pager.return_value = page(row("a.txt"), row("b.txt", 2))
        self.read.side_effect = requests.ConnectionError(self.token)
        result = self.execute()
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason_counts"], {"download_failed": 1})
        self.assertEqual(result["stats"]["reserved_bytes"], 1)
        self.assertNotIn(self.token, json.dumps(result))
        self.read.assert_called_once()
        self.read.side_effect = search.download.DownloadError("identity", self.token)
        with self.assertRaises(ValueError) as exc:
            self.execute()
        self.assertNotIn(self.token, str(exc.exception))

    def test_malformed_or_lossy_documents_are_not_definitive(self):
        self.data["a.txt"] = b"\xff"
        result = self.execute()
        self.assertEqual(result["reason_counts"], {"extraction_failed": 1})
        self.assertFalse(result["complete"])
        self.pager.return_value = page(row("file.pdf"))
        self.data["file.pdf"] = b"x"
        with patch.object(search.importlib.util, "find_spec", return_value=None):
            result = self.execute()
            self.assertEqual(result["reason_counts"], {"parser_unavailable": 1})
        with patch.object(search.importlib.util, "find_spec", return_value=True), \
                patch.object(search.discover, "extract", return_value="x"):
            result = self.execute()
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason_counts"], {"extraction_partial": 1})
        self.assertEqual(len(result["matches"]), 1)

    def test_legacy_failure_drops_raw_messages(self):
        def fail(*_):
            print(self.token, file=sys.stderr)
            raise SystemExit(self.token)
        self.pager.side_effect = [page(row("a.txt"), more=1), SystemExit(self.token)]
        result = self.execute()
        self.assertEqual(len(result["matches"]), 1)
        self.assertFalse(result["complete"])
        self.assertEqual(result["reason_counts"], {"listing_failed": 1})
        self.pager.side_effect = fail
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            self.assertFalse(self.execute()["complete"])
        self.assertEqual(out.getvalue(), "")


class TransportTests(unittest.TestCase):
    def test_native_pager_metadata_and_stream(self):
        token = secrets.token_hex(12)
        args = argparse.ArgumentParser()
        search.add_arguments(args)
        args = args.parse_args(["/docs", "x", "--max-entries", "3"])
        with patch.object(requests.Session, "request", side_effect=AssertionError("network")) as network, \
                patch.object(search.Client, "_request", return_value=page(row("a.txt"))) as directory, \
                patch.object(search.download, "_meta", return_value=object()) as meta, \
                patch.object(search.download, "_stream") as stream:
            def body(session, link, key, handle, length):
                self.assertEqual((link, key, length), (meta.return_value, token, 1))
                self.assertFalse(session.trust_env)
                handle.write(b"x")
                return hashlib.sha256(b"x").hexdigest()

            stream.side_effect = body
            result = search.run(args, None, lambda: token)
            self.assertTrue(result["complete"])
            directory.assert_called_once_with("directory", dict(dir="/docs", start=0, limit=3, web=1))
            self.assertEqual(meta.call_args.args[1:], ((1, "/docs/a.txt", 1), token))
            self.assertEqual(result["matches"][0]["relative_path"], "a.txt")
            stream.side_effect = None
            stream.return_value = hashlib.sha256(b"x").hexdigest()
            with self.assertRaises(ValueError):
                search.run(args, None, lambda: token)
            network.assert_not_called()
