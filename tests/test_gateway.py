"""Offline scope and argument checks at the public MCP gateway boundary."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "bypy-enhanced/scripts"
sys.path.insert(0, str(SCRIPTS))
import bdpan_tools as tools


class GatewayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "samples"
        self.root.mkdir()
        self.credentials = self.base / "absent"
        env = patch.dict(os.environ, {
            "HOME": str(self.base), "USERPROFILE": str(self.base),
            "BYPY_TOKEN_FILE": str(self.credentials), "BYPY_CONFIG_DIR": "", "BDPAN_STATE_KEY_FILE": ""})
        env.start()
        self.addCleanup(env.stop)
        self.dirs = ["--cloud-root", "/samples", "--local-root", str(self.root)]

    def gateway(self, *flags):
        p = argparse.ArgumentParser(allow_abbrev=False)
        tools.add_arguments(p)
        return tools.Gateway(p.parse_args(flags))

    def test_catalog_respects_host_grants(self):
        default = self.gateway()
        self.assertEqual([x["name"] for x in default.tools()], ["baidupan_capabilities"])
        cap = default.call("baidupan_capabilities", {"schemas": True})
        self.assertTrue(cap["ok"])
        self.assertFalse(cap["data"]["account_checked"])
        self.assertEqual(list(cap["data"]["operations"]), ["capabilities"])
        cloud = self.gateway(*self.dirs[:2])
        self.assertEqual({x["name"] for x in cloud.tools()}, {
            "baidupan_capabilities", "baidupan_search_text", "baidupan_share_prepare"})
        full = self.gateway(*self.dirs, "--allow-download")
        self.assertEqual(len(full.tools()), 6)
        props = full.call("baidupan_capabilities", {"schemas": True})["data"]["operations"]
        self.assertNotIn("approved_sha256", props["share-prepare"]["inputSchema"]["properties"])
        self.assertNotIn("approved_sha256", json.dumps(full.tools()))
        self.assertTrue(props["verify-readback"]["local_write"] == "new_directory")

    def test_cloud_scope_rejects_lookalikes_and_side_effects(self):
        gateway = self.gateway(*self.dirs)
        with patch.object(tools, "_invoke") as invoke:
            for path in ("/", "/samples-old", "/SAMPLES", "/samples/../item", "/samples/%2e%2e",
                         "/samples/．", "/samples//item", "/samples/back\\slash", "samples/file"):
                with self.subTest(path=path):
                    resp = gateway.call("baidupan_search_text", dict(remote_root=path, keyword="keyword"))
                    self.assertFalse(resp["ok"])
            for options in (dict(paths=["/samples"]), dict(paths=["/samples/a", "/other/a"]),
                            dict(paths=["/samples/a"], approved_sha256="f" * 64)):
                self.assertFalse(gateway.call("baidupan_share_prepare", options)["ok"])
            self.assertFalse(gateway.call("baidupan_verify_readback", {})["ok"])
            self.assertFalse(gateway.call("baidupan_job_resume", {})["ok"])
            self.assertFalse(gateway.call("arbitrary-command", {})["ok"])
            self.assertFalse(gateway.call("baidupan_search_text", {
                "remote_root": "/samples", "keyword": "X", "with_code": True})["ok"])
            invoke.assert_not_called()
        for scope in ("relative", "/", "/samples/.."):
            with self.assertRaises(ValueError):
                self.gateway("--cloud-root", scope)

    def test_local_root_credential_and_manifest_policy(self):
        gateway = self.gateway(*self.dirs, "--allow-download")
        manifest = self.root / "inventory.json"
        manifest.touch()
        args = dict(remote="/samples", local=str(self.root / "new"), sha256_manifest=str(manifest))
        other = self.base / "samples-old"
        other.mkdir()
        with patch.object(tools, "_invoke") as invoke:
            for key, path in (("local", str(other / "new")), ("local", str(self.root)),
                              ("local", "relative"), ("sha256_manifest", str(self.credentials)),
                              ("directories_manifest", str(other)), ("remote", "/other")):
                self.assertFalse(gateway.call("baidupan_verify_readback", {**args, key: path})["ok"])
            invoke.assert_not_called()
            invoke.return_value = dict(ok=True, operation="verify-readback", data={})
            self.assertTrue(gateway.call("baidupan_verify_readback", args)["ok"])
        self.assertFalse((self.root / "new").exists())
        with patch.dict(os.environ, {"BYPY_TOKEN_FILE": str(manifest)}):
            with self.assertRaises(ValueError):
                self.gateway(*self.dirs)
            with self.assertRaises(ValueError):
                tools.local_path(manifest, self.root)
        for part in (".env", "state.key", "bypy.token.json", ".git", "alias.", "AUX.txt", ".."):
            with self.assertRaises(ValueError):
                tools.local_path(self.root / part, self.root)
        with self.assertRaises(ValueError):
            tools.local_path(str(self.root) + os.sep + "." + os.sep + "file", self.root)
        with self.assertRaises(ValueError):
            tools.local_path(self.root.anchor)

    def test_local_inventory_never_hashes_private_files_or_aliases(self):
        gateway = self.gateway(*self.dirs)
        options = dict(direction="up", remote_root="/samples", local_root=str(self.root))
        secret = self.root / ".env"
        secret.touch()
        with patch.object(tools, "_invoke") as invoke:
            self.assertFalse(gateway.call("baidupan_sync_plan", options)["ok"])
            secret.unlink()
            original = self.base / "outside"
            original.touch()
            alias = self.root / "alias"
            try:
                os.link(original, alias)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    tools.local_path(alias, self.root, kind="file")
                self.assertFalse(gateway.call("baidupan_sync_plan", options)["ok"])
                alias.unlink()
            try:
                alias.symlink_to(self.base, target_is_directory=True)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    tools.local_path(alias / original.name, self.root, kind="file")
                self.assertFalse(gateway.call("baidupan_sync_plan", options)["ok"])
            invoke.assert_not_called()

    def test_jobs_do_not_overlap_local_files_or_bypass_host_flags(self):
        factory = Mock()
        manager = factory.return_value
        manager.tools.return_value = [dict(name="baidupan_job_status")]
        manager.call.return_value = {"ok": True}
        with patch.dict(sys.modules, {"bdpan_jobs": SimpleNamespace(JobManager=factory)}):
            for path in (self.root, self.root / "nested", self.base):
                with self.assertRaises(ValueError):
                    self.gateway(*self.dirs, "--jobs-dir", str(path))
            factory.assert_not_called()
            folder = self.base / "jobs"
            gateway = self.gateway(*self.dirs, "--jobs-dir", str(folder), "--allow-download")
            factory.assert_called_once_with(folder, "/samples", self.root,
                                            allow_upload=False, allow_download=True)
            self.assertFalse(gateway.call("baidupan_job_resume", {})["ok"])
            manager.call.assert_not_called()
            self.assertTrue(gateway.call("baidupan_job_status", {})["ok"])
            manager.call.assert_called_once_with("baidupan_job_status", {})

    def test_cli_receives_structured_input_and_no_live_account(self):
        gateway = self.gateway(*self.dirs)
        item = dict(remote_root="/samples/子目录", keyword="--recursive")
        result = gateway.call("baidupan_search_text", item)
        self.assertEqual(result["code"], "authorization_required")
        self.assertNotIn("子目录", json.dumps(result, ensure_ascii=False))
        with patch.object(tools, "_invoke", side_effect=RuntimeError("synthetic-private-value")):
            result = gateway.call("baidupan_search_text", item)
            self.assertFalse(result["ok"])
            self.assertNotIn("synthetic-private-value", json.dumps(result))
