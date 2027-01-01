import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from treelib import Tree

from plugins.aria2 import Aria2


class Aria2VideoSizes(unittest.TestCase):
    def setUp(self):
        self.plugin = Aria2()
        self.plugin.is_active = True
        self.plugin.add_uri = Mock(return_value="123")
        self.plugin._make_rpc_request = Mock(return_value={"result": {"status": "complete"}})
        self.task = {"taskname": "一斩苍穹", "savepath": "/cartoon", "addition": {"aria2": {}}}
        self.account = Mock(cookie="", USER_AGENT="test")
        self.account.download.side_effect = lambda fids: (
            {"code": 0, "data": [{"fid": fids[0], "download_url": "https://example.invalid/test"}]}, "")
        self.stem = "一斩苍穹(2026).S01E21"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dir = self.root / "cartoon"
        self.dir.mkdir()
        self.enterContext(patch.dict(os.environ, {"QAS_ARIA2_LOCAL_DIR": ""}))

    def submit(self, *entries):
        tree = Tree()
        tree.create_node("root", "root", data={"is_dir": True})
        for fid, name, size in entries:
            tree.create_node(fid, fid, "root", data={"is_dir": False, "fid": fid, "size": size,
                            "path": f"/cartoon/{self.stem}.{name}"})
        self.plugin.run(self.task, account=self.account, tree=tree if entries else None)

    def legacy_latest(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root.resolve())
        name = self.stem + ".mp4"
        latest = {"fid": "current", "name": name, "size": 20}
        self.task["aria2_video_sizes"] = {
            "/downloads/cartoon/" + self.stem.casefold(): {"name": name, "size": 20, "gid": "a" * 16}}
        self.plugin._make_rpc_request.side_effect = lambda method, params: (
            {"error": {"code": 1, "message": "GID old is not found"}} if method == "aria2.tellStatus"
            else {"result": []})
        return latest

    def test_expired_gid_requires_scoped_manual_request_and_verified_directory(self):
        latest = self.legacy_latest()
        self.task["aria2_pending"] = {"current": {"path": "/cartoon/" + latest["name"], "size": 20}}
        self.submit()
        self.assertNotIn("aria2_pending", self.task)
        for root in ("", str(self.dir.resolve())):
            with patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=root):
                self.plugin.run(self.task, account=self.account, manual_latest=latest)
        for suffix in (".mkv", ".mp4", ".mp4.aria2", ".mkv.aria2"):
            existing = self.dir / (self.stem + suffix)
            existing.write_bytes(b"partial")
            self.plugin.run(self.task, account=self.account, manual_latest=latest)
            self.assertEqual(existing.read_bytes(), b"partial")
            existing.unlink()
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_expired_gid_checks_all_queues_and_remembers_cancellation(self):
        latest = self.legacy_latest()
        normal = self.plugin._make_rpc_request.side_effect
        path = "/downloads/cartoon/" + self.stem + ".mkv"
        for method, status in [("aria2.tellStopped", "complete"), ("aria2.tellWaiting", "paused"),
                               ("aria2.tellWaiting", "waiting"), ("aria2.tellActive", "active"),
                               ("aria2.tellStopped", "removed")]:
            def rpc(query, params):
                if query != method:
                    return normal(query, params)
                if query != "aria2.tellActive" and params[0] == 0:
                    return {"result": [{"files": [{"path": "/other"}]}] * 100}
                return {"result": [{"status": status, "files": [{"path": path}]}]}
            with self.subTest(status=status):
                self.plugin._make_rpc_request.side_effect = rpc
                self.plugin.run(self.task, account=self.account, manual_latest=latest)
                self.assertNotIn("aria2_pending", self.task)
        self.plugin._make_rpc_request.side_effect = normal
        self.plugin.run(self.task, account=self.account, manual_latest=latest)
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_expired_gid_rejects_unknown_queues_and_changed_download_identity(self):
        latest = self.legacy_latest()
        normal = self.plugin._make_rpc_request.side_effect
        self.plugin._make_rpc_request.side_effect = lambda method, params: (
            {} if method == "aria2.tellWaiting" else normal(method, params))
        self.plugin.run(self.task, account=self.account, manual_latest=latest)
        self.account.download.assert_not_called()
        self.plugin._make_rpc_request.side_effect = normal
        self.account.download.side_effect = None
        for changes in ({"fid": "different"}, {"file_name": "other.mp4"}, {"size": 21}, {"size": None}):
            item = {"fid": latest["fid"], "file_name": latest["name"], "size": latest["size"],
                    "download_url": "https://example.invalid/test", **changes}
            self.account.download.return_value = ({"code": 0, "data": [item]}, "")
            self.plugin.run(self.task, account=self.account, manual_latest=latest)
        self.assertEqual(self.account.download.call_count, 4)
        self.plugin.add_uri.assert_not_called()

    def test_same_batch_selects_largest_across_extensions_and_keeps_subtitles(self):
        self.task["addition"]["aria2"]["download_subtitles"] = True
        self.submit(("a", "mp4", 656), ("b", "mkv", 2560), ("c", "srt", 50))
        self.assertEqual([c.args[0] for c in self.account.download.call_args_list], [["b"], ["c"]])
        self.assertEqual(self.plugin.add_uri.call_args_list[0].args[0][1]["out"], self.stem + ".mkv")
        self.plugin._make_rpc_request.return_value = {"result": {"status": "complete", "totalLength": "2560"}}
        self.submit(("d", "mp4", 2560), ("e", "mov", 400))
        self.assertEqual(self.plugin.add_uri.call_count, 2)

    def test_legacy_pending_size_can_be_resolved_before_larger_winner_is_queued(self):
        self.task["aria2_pending"] = {"smaller": "/cartoon/" + self.stem + ".mp4"}
        self.account.download.side_effect = lambda fs: ({"code": 0, "data": [{
            "fid": fs[0], "size": 1 if fs[0] == "smaller" else 2, "download_url": "https://example.invalid"}]}, "")
        self.submit(("larger", "mkv", 2))
        self.plugin.add_uri.assert_called_once()
        self.assertEqual(self.plugin.add_uri.call_args.args[0][1]["out"], self.stem + ".mkv")

    def test_rpc_only_accepts_larger_different_extension_and_holds_same_extension(self):
        self.submit(("1", "mp4", 1))
        self.plugin._make_rpc_request.return_value = {"result": {"status": "complete", "totalLength": "1"}}
        self.submit(("2", "mkv", 2))
        self.plugin._make_rpc_request.return_value = {"result": {"status": "complete", "totalLength": "2"}}
        self.submit(("3", "mkv", 3))
        self.assertEqual(self.plugin.add_uri.call_count, 2)
        self.assertIn("3", self.task["aria2_pending"])

    def test_small_or_equal_history_skips_all_rpc(self):
        self.submit(("1", "mkv", 20))
        self.plugin._make_rpc_request.return_value = {"result": {"status": "complete", "totalLength": "20"}}
        self.submit()
        self.plugin._make_rpc_request.reset_mock()
        self.submit(("2", "mp4", 20), ("3", "avi", 19))
        self.plugin._make_rpc_request.assert_not_called()
        self.plugin.add_uri.assert_called_once()

    def test_shared_directory_bare_filename_has_no_ownership(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        self.stem = "01"
        previous = self.dir / "01.mp4"
        previous.write_bytes(b"old")
        self.submit(("new", "mkv", 5))
        self.plugin.add_uri.assert_not_called()
        self.assertEqual(previous.read_bytes(), b"old")

    def test_only_confirmed_completion_is_counted_and_failed_video_gets_new_link(self):
        self.plugin.add_uri.side_effect = ["first", "second"]
        self.account.download.side_effect = [
            ({"code": 0, "data": [{"fid": "new", "download_url": "https://example.invalid/old"}]}, ""),
            ({"code": 0, "data": [{"fid": "new", "download_url": "https://example.invalid/fresh"}]}, ""),
        ]
        with patch("plugins.aria2.time.time", return_value=200) as now:
            self.submit(("new", "mkv", 10))
            self.assertNotIn("aria2_video_sizes", self.task)
            self.plugin._make_rpc_request.return_value = {"result": {"status": "error", "errorCode": "5"}}
            self.submit()
            self.assertIn("new", self.task["aria2_pending"])
            self.plugin.add_uri.assert_called_once()
            now.return_value = 240
            self.submit()
        self.assertEqual(self.plugin.add_uri.call_args.args[0][0], ["https://example.invalid/fresh"])
        self.assertNotIn("aria2_video_sizes", self.task)
        self.assertEqual(self.task["aria2_tracking"]["new"]["gid"], "second")
        self.plugin._make_rpc_request.return_value = {"result": {"status": "complete", "totalLength": "10"}}
        self.submit()
        self.assertEqual(next(iter(self.task["aria2_video_sizes"].values()))["gid"], "second")
        self.assertNotIn("aria2_tracking", self.task)
        self.assertEqual(self.plugin.add_uri.call_count, 2)

    def test_failed_partial_with_control_file_can_retry_without_overwriting_local_files(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        target = self.dir / (self.stem + ".mkv")
        control = self.dir / (self.stem + ".mkv.aria2")
        with patch("plugins.aria2.time.time", return_value=100) as now:
            self.submit(("new", "mkv", 5))
            target.write_bytes(b"xxxxx")
            control.write_bytes(b"state")
            self.plugin._make_rpc_request.return_value = {"result": {"status": "error", "errorCode": "6"}}
            now.return_value = 200
            self.submit()
        self.assertEqual(self.plugin.add_uri.call_count, 2)
        self.assertEqual(self.plugin.add_uri.call_args.args[0][1]["allow-overwrite"], "false")
        self.assertEqual(target.read_bytes(), b"xxxxx")
        self.assertEqual(control.read_bytes(), b"state")

    def test_transient_error_budget_is_not_reset_after_each_submission(self):
        self.plugin._make_rpc_request.return_value = {"result": {"status": "error", "errorCode": "2"}}
        with patch("plugins.aria2.time.time", return_value=100) as now:
            self.submit(("new", "mkv", 5))
            for step in (200, 300, 400, 500):
                now.return_value = step
                self.submit()
        self.assertEqual(self.plugin.add_uri.call_count, 3)
        self.assertNotIn("aria2_video_sizes", self.task)
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)

    def test_manually_removed_staged_download_preserves_both_files_and_stops(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        self.submit(("new", "mkv", 10))
        stage = self.dir / self.plugin.add_uri.call_args.args[0][1]["out"]
        stage.write_bytes(b"part")
        self.plugin._make_rpc_request.return_value = {"result": {"status": "removed"}}
        self.submit()
        self.submit()
        self.assertEqual(stage.read_bytes(), b"part")
        self.assertEqual(old.read_bytes(), b"old")
        self.assertNotIn("aria2_pending_upgrades", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.plugin.add_uri.assert_called_once()

    def test_staged_completion_checks_bytes_and_removes_only_smaller_videos(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        target = self.dir / (self.stem + ".mkv")
        target.write_bytes(b"xx")
        subtitle = self.dir / (self.stem + ".srt")
        subtitle.write_bytes(b"sub")
        other = self.dir / "other.mp4"
        other.write_bytes(b"1")
        self.submit(("new", "mkv", 5))
        options = self.plugin.add_uri.call_args.args[0][1]
        stage = self.dir / options["out"]
        stage.write_bytes(b"bad")
        result = {"status": "complete", "totalLength": "5", "files": [{"path": "/downloads/cartoon/" + stage.name}]}
        self.plugin._make_rpc_request.return_value = {"result": result}
        self.submit()
        self.assertEqual(target.read_bytes(), b"xx")
        self.assertEqual(old.read_bytes(), b"old")
        stage.write_bytes(b"large")
        self.submit()
        self.assertEqual(target.read_bytes(), b"large")
        self.assertFalse(old.exists())
        self.assertFalse(stage.exists())
        self.assertTrue(other.exists())
        self.assertTrue(subtitle.exists())
        self.assertNotIn("aria2_pending_upgrades", self.task)
        self.submit(("equal", "mov", 5), ("smaller", "mp4", 4))
        self.plugin.add_uri.assert_called_once()

    def test_failed_staged_upgrade_preserves_old_and_requeues(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        self.submit(("new", "mp4", 5))
        self.plugin._make_rpc_request.return_value = {"result": {"status": "error", "errorCode": "2"}}
        self.plugin.add_uri.return_value = None
        self.submit()
        self.assertIn("new", self.task["aria2_pending"])
        self.assertEqual(old.read_bytes(), b"old")

    def test_staged_retry_waits_for_mount_and_never_targets_the_original(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        with patch("plugins.aria2.time.time", return_value=100) as now:
            self.submit(("new", "mp4", 5))
            self.plugin._make_rpc_request.return_value = {"result": {"status": "error", "errorCode": "2"}}
            self.submit()
            now.return_value = 200
            os.environ["QAS_ARIA2_LOCAL_DIR"] = ""
            self.submit()
            self.plugin.add_uri.assert_called_once()
            os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
            self.submit()
        self.assertEqual(self.plugin.add_uri.call_count, 2)
        targets = [call.args[0][1]["out"] for call in self.plugin.add_uri.call_args_list]
        self.assertNotEqual(targets[0], targets[1])
        for target in targets:
            self.assertTrue(target.startswith(self.stem + ".mp4.qas-"))
            self.assertRegex(target, r"\.qas-[0-9a-f]{32}\.part$")
        self.assertEqual(old.read_bytes(), b"old")

    def test_upgrade_rpc_displays_episode_and_uses_nonce_for_gid(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        self.task["taskname"] = "我们生活在南京 (2026)"
        self.stem = self.task["taskname"] + ".S01E02"
        (self.dir / (self.stem + ".mkv")).write_bytes(b"old")
        self.submit(("new", "mp4", 10))
        options = self.plugin.add_uri.call_args.args[0][1]
        self.assertTrue(options["out"].startswith(self.stem + ".mp4.qas-"))
        nonce = options["out"].rsplit(".qas-", 1)[1].removesuffix(".part")
        self.assertEqual(options["gid"], nonce[:16])
        self.assertEqual(options["allow-overwrite"], "false")
        self.assertEqual(options["auto-file-renaming"], "false")

    def test_legacy_stage_recovers_existing_gid_and_finishes_without_resubmitting(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        name = self.stem + ".mkv"
        target = self.dir / name
        target.write_bytes(b"old")
        nonce = "f1" * 16
        stage = self.dir / (".qas-" + nonce + ".part")
        stage.write_bytes(b"large")
        control = self.dir / (stage.name + ".aria2")
        control.write_bytes(b"state")
        self.task["aria2_pending"] = {"new": {"path": "/cartoon/" + name, "size": 5, "stage": stage.name}}
        status = {"status": "active", "files": [{"path": "/downloads/cartoon/" + stage.name}]}
        self.plugin._make_rpc_request.return_value = {"result": status}
        self.submit()
        record = next(iter(self.task["aria2_pending_upgrades"].values()))
        self.assertEqual((record["gid"], record["stage"]), (nonce[:16], stage.name))
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(control.read_bytes(), b"state")
        status.update(status="complete", totalLength="5")
        self.submit()
        self.assertEqual(target.read_bytes(), b"old")
        control.unlink()
        self.submit()
        self.assertEqual(target.read_bytes(), b"large")
        self.assertNotIn("aria2_pending_upgrades", self.task)
        self.plugin.add_uri.assert_not_called()

    def test_long_upgrade_stage_keeps_episode_and_reserves_control_filename_bytes(self):
        name = "南" * 42 + "京" * 33 + ".S01E03.mp4"
        stage = Aria2._upgrade_stage(name)
        self.assertTrue(stage.startswith("南"))
        self.assertIn(".S01E03.mp4.qas-", stage)
        self.assertLessEqual(len((stage + ".aria2__temp").encode("utf-8")), 255)
        self.assertEqual(Aria2._upgrade_gid(name, stage), stage.rsplit(".qas-", 1)[1][:16])
        with self.assertRaises(ValueError):
            Aria2._upgrade_gid(name[:50] + "别" + name[51:], stage)
        for bad in ("长" * 90 + ".mkv", "../x.mp4", "x\\y.mp4", "x:y.mp4", "x\x00.mkv", "x\n.mkv"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                Aria2._upgrade_stage(bad)

    def test_upgrade_stage_rejects_mismatched_names_and_paths(self):
        name = self.stem + ".mkv"
        valid = Aria2._upgrade_stage(name)
        for bad in ("../" + valid, "other" + valid, valid.replace(".mkv", ".mp4"),
                    valid + ".aria2", ".qas-" + "0" * 31 + ".part", None):
            with self.subTest(stage=bad), self.assertRaises(ValueError):
                Aria2._upgrade_gid(name, bad)

    def test_lost_rpc_and_evicted_gid_have_different_retry_behaviour(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        self.submit(("new", "mkv", 10))
        stage = self.dir / self.plugin.add_uri.call_args.args[0][1]["out"]
        stage.write_bytes(b"partial")
        self.plugin._make_rpc_request.return_value = {}
        self.submit()
        self.assertIn("aria2_pending_upgrades", self.task)
        self.assertTrue(stage.exists())
        self.plugin._make_rpc_request.return_value = {"error": {"code": 1, "message": "GID 123 is not found"}}
        self.submit()
        self.assertEqual(stage.read_bytes(), b"partial")
        self.assertEqual(old.read_bytes(), b"old")
        self.assertNotIn("aria2_pending_upgrades", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.submit()
        self.plugin.add_uri.assert_called_once()

    def test_lost_add_response_recovers_gid_before_issuing_another_download(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        (self.dir / (self.stem + ".mp4")).write_bytes(b"old")
        self.plugin.add_uri.return_value = None
        self.submit(("new", "mkv", 5))
        self.assertIn("new", self.task["aria2_pending"])
        options = self.plugin.add_uri.call_args.args[0][1]
        self.plugin._make_rpc_request.return_value = {"result": {
            "status": "waiting", "files": [{"path": options["dir"] + "/" + options["out"]}]}}
        self.submit()
        self.plugin.add_uri.assert_called_once()
        self.assertNotIn("aria2_pending", self.task)
        self.assertEqual(next(iter(self.task["aria2_pending_upgrades"].values()))["gid"], options["gid"])

    def test_backfill_ignores_cloud_upgrade_staging_directory(self):
        self.task["addition"]["aria2"].update({"download_existing": True, "download_subdir": True})
        self.account.savepath_fid = {"/cartoon": "cartoon"}
        self.account.ls_dir.return_value = {"code": 0, "data": {"list": [{
            "dir": True, "file_name": ".qas-upgrade-" + "a" * 24, "fid": "internal"}]}}
        self.submit()
        self.account.ls_dir.assert_called_once_with("cartoon")

    def test_unusable_mount_keeps_new_tree_for_retry_and_never_writes(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        self.task["addition"]["aria2"]["save_path"] = "../escape"
        self.submit(("new", "mkv", 5))
        self.plugin.add_uri.assert_not_called()
        self.assertIn("new", self.task["aria2_pending"])

    def test_persisted_staging_data_cannot_point_outside_matching_task(self):
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(self.root)
        old = self.dir / (self.stem + ".mp4")
        old.write_bytes(b"old")
        self.submit(("new", "mkv", 5))
        key = next(iter(self.task["aria2_pending_upgrades"]))
        record = self.task["aria2_pending_upgrades"][key]
        record["stage"] = "../elsewhere"
        saved = copy.deepcopy(record)
        self.submit()
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual(record, saved)
