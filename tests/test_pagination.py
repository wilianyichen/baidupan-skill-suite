"""A short first page must not turn a conflict into a new upload."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.bdpan_client import BaiduNetdiskClient


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.client = BaiduNetdiskClient.__new__(BaiduNetdiskClient)

    def test_follow_short_page(self):
        self.client.request_json = Mock(side_effect=[
            dict(errno=0, list=[dict(path="/dir/one")], has_more=1),
            dict(errno=0, list=[dict(path="/dir/two")], has_more="0")])
        self.assertEqual(len(self.client.list_dir("/dir")), 2)
        self.assertEqual(self.client.request_json.call_args.kwargs["params"]["start"], 1)

    def test_incomplete_or_repeated_pages_are_not_an_empty_directory(self):
        for reply in (dict(list=[]), dict(errno=0, list=[], has_more=1),
                      dict(errno=0, list=[dict(path="/wrong")]),
                      dict(errno=0, list=[dict(path="/dir/file")], has_more=1),
                      dict(errno=0, list=[], has_more=2)):
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                self.client.request_json = Mock(return_value=reply)
                self.client.list_dir("/dir")
