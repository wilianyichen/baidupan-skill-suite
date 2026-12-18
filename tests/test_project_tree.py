"""Offline project tree and single-directory publication checks."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bypy-enhanced/scripts"), str(ROOT)]
import bdpan_project_tree as tree
from bdpan_job_store import JobError
from bdpan_target import Problem


def entry(path, ident, size=None):
    return dict(path=path, fs_id=ident, server_filename=path.rsplit("/", 1)[1],
                size=0 if size is None else size, isdir=int(size is None))


class CreationTests(unittest.TestCase):
    path = "/isolated/新项目"

    def test_create_exactly_once_without_parent_probe(self):
        with patch.object(tree.requests, "Session") as session:
            http = session.return_value.__enter__.return_value
            response = http.post.return_value.__enter__.return_value
            response.status_code = 200
            response.json.return_value = {"errno": 0, "path": self.path, "fs_id": "10001", "isdir": 1}
            token = "fixture"
            self.assertEqual(tree.mkdir_one(self.path, token), 10001)
            http.get.assert_not_called()
            http.post.assert_called_once_with(
                tree.XPAN, params={"method": "create", "access_token": token},
                data={"path": self.path, "isdir": "1", "rtype": "0"},
                headers={"User-Agent": "pan.baidu.com"}, timeout=(10, 40), allow_redirects=False)
            self.assertFalse(http.trust_env)
            session.return_value.__exit__.assert_called_once()

    def test_no_retry_or_adoption_after_unconfirmed_mkdir(self):
        good = dict(path=self.path, fs_id=7, errno=0)
        for response in (None, {}, {"path": self.path, "fs_id": 7}, dict(good, errno=False),
                         dict(good, errno=-30), dict(good, error_code=10),
                         dict(good, path=self.path + " (1)"), dict(good, fs_id=0),
                         dict(good, fs_id=True), dict(good, isdir=0),
                         TimeoutError("hidden marker"), SystemExit("hidden marker")):
            with self.subTest(response=response), patch.object(tree.requests, "Session") as session:
                http = session.return_value.__enter__.return_value
                r = http.post.return_value.__enter__.return_value
                r.status_code = 200
                r.json.side_effect = [response]
                with self.assertRaisesRegex(JobError, "^mkdir_uncertain$"):
                    tree.mkdir_one(self.path, "fixture")
                http.post.assert_called_once()
                session.return_value.__exit__.assert_called_once()

    def test_http_error_or_timeout_never_retried(self):
        for fault in (None, tree.requests.Timeout("hidden marker")):
            with patch.object(tree.requests, "Session") as session:
                http = session.return_value.__enter__.return_value
                http.post.side_effect = fault
                r = http.post.return_value.__enter__.return_value
                r.status_code = 307
                r.json.return_value = {"errno": 0, "path": self.path, "fs_id": 7}
                with self.assertRaisesRegex(JobError, "^mkdir_uncertain$"):
                    tree.mkdir_one(self.path, "fixture")
                http.post.assert_called_once()
                r.json.assert_not_called()

    def test_invalid_path_no_submission(self):
        with patch.object(tree.requests, "Session") as factory:
            for path in ["/", "x", "/root//child", "/root/../other", "/x%2Fy"]:
                with self.assertRaises(JobError):
                    tree.mkdir_one(path, "fixture")
            factory.assert_not_called()


class ProjectTreeTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(directories=["d/空 目录", "d"], files=[
            dict(path="a", size=4, sha256="a" * 64),
            dict(path="d/a", size=9, sha256="b" * 64)])
        self.rows = {
            "/p": [entry("/p/a", "41", 4), entry("/p/d", 42)],
            "/p/d": [entry("/p/d/空 目录", 43)],
            "/p/d/空 目录": [],
        }
        self.stage = "/p/d/.bdpan-stage-" + "c" * 32

    def inspect(self, completed=1, *, stage=None, rows=None):
        data = rows if rows is not None else self.rows
        return tree.inspect_tree(data.__getitem__, "/p", self.plan, completed, stage=stage)

    def test_complete_exact_forest_or_empty_prefix(self):
        self.assertEqual(self.inspect(), {"a": 41})
        self.rows["/p/d"].append(entry("/p/d/a", 44, 9))
        self.assertEqual(self.inspect(2), {"a": 41, "d/a": 44})
        with self.assertRaises(JobError):
            self.inspect()
        self.rows["/p/d"].pop()
        self.rows["/p"].pop(0)
        self.assertEqual(self.inspect(0), {})
        with self.assertRaises(JobError):
            self.inspect()

    def test_only_exact_stage_in_current_directory_is_optional(self):
        self.assertEqual(self.inspect(stage=self.stage), {"a": 41})
        self.rows["/p/d"].append(entry(self.stage, 44, 9))
        self.assertEqual(self.inspect(stage=self.stage), {"a": 41})
        for stage in (None, self.stage[:-1] + "d"):
            with self.assertRaises(JobError):
                self.inspect(stage=stage)
        for extra in [entry(self.stage, 44), entry(self.stage, 44, 8), entry(self.stage, 41, 9)]:
            self.rows["/p/d"][-1] = extra
            with self.assertRaises(JobError):
                self.inspect(stage=self.stage)

    def test_invalid_stage_or_plan_stops_before_listing(self):
        cases = [(1, "/p/.bdpan-stage-" + "c" * 32), (1, "/p/d/file"),
                 (1, self.stage + "/foo"), (2, self.stage), (True, None), (-1, None), (3, None)]
        read = Mock()
        for count, stage in cases:
            with self.assertRaises(JobError):
                tree.inspect_tree(read, "/p", self.plan, count, stage=stage)
        for extra in ("d", "D", "a", "../sibling", "new/nonexistent", "d/.bdpan-stage-x",
                      "d/空 目录", "d/空 目錄/../extra"):
            bad = deepcopy(self.plan)
            bad["directories"].append(extra)
            with self.assertRaises(JobError):
                tree.inspect_tree(read, "/p", bad, 1)
        for path in ["/", "/bad/..", "/sibling//test", "relative"]:
            with self.assertRaises(JobError):
                tree.inspect_tree(read, path, self.plan, 1)
        read.assert_not_called()

    def test_never_descend_into_unexpected_or_missing_folders(self):
        for row in (entry("/p/other", 55), entry("/p/D", 55), entry("/p2/d", 55),
                    entry("/p/d", 55, 5), entry("/p/d/空 目录", 55), None):
            read = Mock(return_value=self.rows["/p"][:1] + ([row] if row else []))
            with self.assertRaisesRegex(JobError, "^project_tree_mismatch$"):
                tree.inspect_tree(read, "/p", self.plan, 1)
            read.assert_called_once_with("/p")

    def test_ambiguous_or_incomplete_listings(self):
        file = self.rows["/p"][0]
        for update in [dict(size=3), dict(size=True), dict(isdir=2), dict(fs_id="0"),
                       dict(fs_id="42"), dict(fs_id=43), dict(fs_id=True), dict(errno=-9),
                       dict(error_code=4), dict(server_filename="A"), dict(path="/p/other/a")]:
            rows = deepcopy(self.rows)
            rows["/p"][0] = dict(file, **update)
            with self.subTest(update=update), self.assertRaises(JobError):
                self.inspect(rows=rows)
        for rows in (None, {}, "empty", [None], [file, dict(file, fs_id=55)], [{}], [entry("/p/A", 7, 4)]):
            with self.assertRaises(JobError):
                self.inspect(rows={**self.rows, "/p/d/空 目录": rows})
        with self.assertRaises(JobError):
            self.inspect(rows={**self.rows, "/p": self.rows["/p"] + [dict(file, fs_id=50)]})

    def test_transport_failure_distinguished_and_private(self):
        for error in (ValueError("secret value"), SystemExit("secret value"),
                      Problem("directory_tls"), Problem("directory_transport")):
            expected = Problem if str(error) == "directory_transport" else JobError
            with self.assertRaises(expected) as caught:
                tree.inspect_tree(Mock(side_effect=error), "/p", self.plan, 1)
            self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
