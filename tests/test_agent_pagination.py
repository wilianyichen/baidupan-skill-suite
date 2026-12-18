"""Offline XPAN list contracts used by Agent planning, checks, and sharing."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bypy-enhanced/scripts"))
from bdpan_target import Problem
from bdpan_xpan_share import Client, _more, _response, check_row_status


def response(**fields):
    reply = Mock(status_code=200, content=b"{}")
    reply.json.return_value = fields
    return _response(reply, "directory")


class AgentPagination(unittest.TestCase):
    def setUp(self):
        self.client = Client("synthetic", "example")
        self.client._request = Mock(side_effect=AssertionError("unexpected page"))

    def pages(self, *items):
        self.client._request.reset_mock()
        self.client._request.side_effect = items

    def queries(self):
        return [(call.args[1]["start"], call.args[1]["limit"])
                for call in self.client._request.call_args_list]

    def test_conflicting_or_malformed_response_cannot_certify_empty_listing(self):
        for status in ({}, {"errno": 0, "error_code": 20016}, {"errno": False},
                       {"error_code": "00"}, {"errno": 0, "error_code": None}):
            with self.subTest(status=status), self.assertRaisesRegex(Problem, "unknown_status"):
                response(list=[], **status)
        self.assertEqual(response(errno=0, error_code="0", list=[])["list"], [])
        self.assertEqual(response(error_code="0", list=[])["list"], [])
        with self.assertRaisesRegex(Problem, "token_expired"):
            response(error_code=20016, list=[])

    def test_pagination_aliases_must_agree(self):
        for flags in ({"has_more": 0, "hasmore": 1}, {"hasmore": "yes"},
                      {"has_more": None}, {"has_more": False}):
            with self.subTest(flags=flags), self.assertRaisesRegex(Problem, "pagination_unknown"):
                _more(flags, 1, 5)
        with self.assertRaisesRegex(Problem, "pagination_stalled"):
            _more({"hasmore": 1}, 0, 5)
        self.assertTrue(_more({"has_more": "1", "hasmore": 1}, 1, 5))
        self.assertFalse(_more({"has_more": 0}, 1, 1))

    def test_untrusted_item_status_invalidates_the_whole_page(self):
        check_row_status({"errno": "0", "error_code": 0})
        for row in (None, {"errno": None}, {"errno": False}, {"errno": 0, "error_code": -1}):
            with self.subTest(row=row), self.assertRaisesRegex(Problem, "directory_row_error"):
                check_row_status(row)
        bad = dict(path="/scope/b", errno=0, error_code=111)
        self.pages(dict(list=[dict(path="/scope/a"), bad]))
        with self.assertRaisesRegex(Problem, "directory_row_error"):
            self.client.list_files("/scope")
        self.pages(dict(share_id=5, uk=9, list=[bad]))
        with self.assertRaisesRegex(Problem, "directory_row_error"):
            self.client.entries()

    def test_zero_budget_distinguishes_empty_directory_without_fetching_a_full_page(self):
        self.pages(dict(list=[]))
        self.assertEqual(self.client.list_files("/scope", max_entries=0), [])
        self.assertEqual(self.queries(), [(0, 1)])
        self.pages(dict(list=[dict(path="/scope/a")]))
        with self.assertRaisesRegex(Problem, "inventory_budget"):
            self.client.list_files("/scope", max_entries=0)
        self.assertEqual(self.queries(), [(0, 1)])

    def test_positive_next_page_flag_or_extra_row_proves_overflow(self):
        rows = [dict(path="/scope/a"), dict(path="/scope/b")]
        for page in (dict(list=rows[:1], hasmore=1), dict(list=rows)):
            self.pages(page)
            with self.assertRaisesRegex(Problem, "inventory_budget"):
                self.client.list_files("/scope", max_entries=1)
            self.assertEqual(self.queries(), [(0, 2)])
        self.pages(dict(list=rows[:1], has_more=1), dict(list=rows[1:], has_more=0))
        self.assertEqual(self.client.list_files("/scope", max_entries=2), rows)
        self.assertEqual(self.queries(), [(0, 3), (1, 2)])

    def test_full_unflagged_page_requires_one_row_probe_at_exact_limit(self):
        rows = [dict(path=f"/scope/{i}") for i in range(1000)]
        self.pages(dict(list=rows), dict(list=[]))
        self.assertEqual(self.client.list_files("/scope", max_entries=1000), rows)
        self.assertEqual(self.queries(), [(0, 1000), (1000, 1)])
        self.pages(dict(list=rows), dict(list=[dict(path="/scope/extra")]))
        with self.assertRaisesRegex(Problem, "inventory_budget"):
            self.client.list_files("/scope", max_entries=1000)
        self.assertEqual(self.queries(), [(0, 1000), (1000, 1)])
