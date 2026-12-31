import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch

from treelib import Tree

import quark_auto_save as qas
from plugins.aria2 import Aria2


class Aria2MissingPartialTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = root / "cartoon"
        self.folder.mkdir()
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=str(root), QAS_ARIA2_STAGE_NEW="1",
                                     QAS_HTTPS_DIRECT_HOSTS=""))
        self.name = "测试剧.S01E04.mkv"
        self.key = "/downloads/cartoon/测试剧.s01e04"
        self.target = self.folder / self.name
        self.part = self.folder / (self.name + ".qas.part")
        self.content = b"data" * 262145
        self.md5 = hashlib.md5(self.content, usedforsecurity=False).hexdigest()
        self.gid = "f" * 16
        self.missing = {"error": {"code": 1, "message": f"GID {self.gid} is not found"}}
        self.plugin = Aria2()
        self.plugin.is_active = True
        self.plugin.add_uri = Mock(return_value=self.gid)
        self.plugin._make_rpc_request = Mock(side_effect=self.rpc)
        self.task = {"taskname": "测试剧", "savepath": "/cartoon", "addition": {"aria2": {}},
                     "aria2_pending": {"file04": {"path": "/cartoon/" + self.name, "size": len(self.content)}}}
        self.account = Mock(cookie="PRIVATE_COOKIE", USER_AGENT="test", savepath_fid={"/cartoon": "folder"})
        self.item = dict(fid="file04", file_name=self.name, size=str(len(self.content)), pdir_fid="folder",
                         md5=self.md5.upper(), download_url="https://example.invalid/PRIVATE_URL")
        self.account.download.return_value = ({"code": 0, "data": [self.item]}, "")
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.client = self.enterContext(patch("scripts.recover_aria2_tls.Quark"))
        self.probe = self.enterContext(patch("scripts.recover_aria2_tls.requests.get"))

    def rpc(self, method, params):
        return self.missing if method == "aria2.tellStatus" else {"result": []}

    def submit(self):
        self.plugin.run(self.task, account=self.account)
        self.part.write_bytes(self.content)
        return self.task["aria2_tracking"]["file04"]

    def test_edit_share_during_season_one_publishes_original_name_after_delayed_control_release(self):
        self.task.update(shareurl="https://pan.quark.cn/s/old", replace="{TASKNAME}.S01E{E}.{EXT}")
        self.submit()
        edited = dict(self.task, shareurl="https://pan.quark.cn/s/new", replace="{TASKNAME}.S02E{E}.{EXT}")
        qas.Config.restore_transfer_state([edited], [self.task])
        edited = json.loads(json.dumps(edited))
        size = str(len(self.content))
        status = dict(status="complete", errorCode="0", completedLength=size, totalLength=size,
                      files=[dict(path="/downloads/cartoon/" + self.part.name, completedLength=size)])
        self.plugin._make_rpc_request.side_effect = lambda *_: {"result": status}
        control = Path(str(self.part) + ".aria2")
        control.touch()
        season_two = self.folder / self.name.replace("S01", "S02")
        season_two.write_bytes(b"second season")
        with patch("plugins.aria2.time.time", return_value=1000):
            for _ in range(3):
                self.plugin.run(edited, account=self.account)
                self.assertFalse(self.target.exists())
                self.assertIn("file04", edited["aria2_tracking"])
            self.assertFalse(list(qas.download_followups({"tasklist": [edited]})))
        control.unlink()
        with patch("plugins.aria2.time.time", return_value=1600):
            self.assertTrue(list(qas.download_followups({"tasklist": [edited]})))
            self.plugin.run(edited, account=self.account)
        self.assertNotIn("aria2_tracking", edited)
        self.assertEqual(edited["aria2_video_sizes"][self.key]["gid"], self.gid)
        self.assertEqual(edited["replace"], "{TASKNAME}.S02E{E}.{EXT}")
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertEqual(season_two.read_bytes(), b"second season")
        self.assertFalse(self.part.exists())
        self.plugin.add_uri.assert_called_once()

    def test_missing_gid_after_control_file_gone_rechecks_digest_without_resubmission(self):
        self.submit()
        control = Path(str(self.part) + ".aria2")
        control.touch()
        self.plugin.run(self.task, account=self.account)
        self.assertFalse(self.target.exists())
        self.assertIn("file04", self.task["aria2_tracking"])
        control.unlink()
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertNotIn("aria2_tracking", self.task)
        self.plugin.add_uri.assert_called_once()

    def test_inflight_rename_publishes_only_completed_original_partial(self):
        record = self.submit()
        record["partial_source"] = "S01E04.2026.2160p.60fps.HQ.WEB-DL.H265.10bit.DTS.5.1.mkv"
        original = self.folder / (record["partial_source"] + ".qas.part")
        self.part.rename(original)
        size = str(len(self.content))
        status = {"status": "active", "completedLength": size, "totalLength": size,
                  "files": [{"path": "/downloads/cartoon/" + original.name, "completedLength": size}]}
        self.plugin._make_rpc_request.side_effect = lambda method, params: (
            {"result": status} if method == "aria2.tellStatus" else {"result": []})
        self.plugin.run(self.task, account=self.account)
        self.assertTrue(original.exists())
        self.assertFalse(self.target.exists())
        status["status"] = "complete"
        control = Path(str(original) + ".aria2")
        control.touch()
        self.plugin.run(self.task, account=self.account)
        self.assertFalse(self.target.exists())
        control.unlink()
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertFalse(original.exists())
        self.assertEqual(self.task["aria2_video_sizes"][self.key]["gid"], self.gid)
        self.plugin.add_uri.assert_called_once()

    def test_inflight_rename_missing_gid_still_requires_verified_source(self):
        record = self.submit()
        record["partial_source"] = "S01E04_4K_HDR_60fps.mkv"
        self.part.rename(self.folder / (record["partial_source"] + ".qas.part"))
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertIn("MD5 校验通过", self.output.getvalue())

    def test_inflight_rename_rejects_non_media_and_paths(self):
        record = self.submit()
        for source in ("../odd.mkv", r"dir\odd.mkv", "/odd.mkv", "odd.mp4", "a.txt", None):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.plugin._output_name(dict(record, partial_source=source))

    def test_missing_gid_publishes_only_after_full_digest_without_redownloading(self):
        record = self.submit()
        self.assertEqual(record["md5"], self.md5)
        self.assertNotIn("PRIVATE_", json.dumps(self.task))
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertFalse(self.part.exists())
        self.assertNotIn("aria2_tracking", self.task)
        self.assertEqual(self.task["aria2_video_sizes"][self.key],
                         dict(size=len(self.content), name=self.name, gid=self.gid, confirmed=True))
        self.assertIn("MD5 校验通过，已安全发布", self.output.getvalue())
        self.assertIn("已确认下载完成", self.output.getvalue())
        self.plugin.add_uri.assert_called_once()
        self.account.download.assert_called_once()
        self.client.assert_not_called()

    def prepare_multipart(self):
        self.item.update(md5="a"*32, download_url="https://dl.drive.quark.cn/PRIVATE_URL")
        self.submit()
        self.client.return_value.get_fids.return_value = [{"fid": "folder", "file_path": "/cartoon"}]
        self.client.return_value.download.return_value = self.account.download.return_value
        probes = []
        for pos in (0, len(self.content) - 1):
            probe = Mock(status_code=206, headers={
                "Content-Length": "1", "Content-Range": f"bytes {pos}-{pos}/{len(self.content)}",
                "x-oss-object-type": "Multipart", "ETag": '"' + "f"*32 + '-2"', "x-oss-hash-crc64ecma": "9876"})
            probe.iter_content.return_value = iter([self.content[pos:pos + 1]])
            probes.append(contextlib.nullcontext(probe))
        self.probe.side_effect = probes

    def test_multipart_binds_account_path_fid_and_two_probes_to_read_only_file(self):
        self.prepare_multipart()
        checked = []

        def crc(source, deadline):
            self.assertEqual(source.mode, "rb")
            self.assertTrue(os.path.samestat(self.part.lstat(), os.fstat(source.fileno())))
            self.assertEqual(deadline, self.client.return_value.deadline)
            source.seek(0)
            checked.append(source.read())
            return 9876

        with patch("scripts.recover_aria2_tls.file_crc64", side_effect=crc):
            self.plugin.run(self.task, account=self.account)
        self.assertEqual(checked, [self.content])
        self.client.assert_called_once_with(self.account.cookie)
        self.client.return_value.get_fids.assert_called_once_with(["/cartoon"])
        self.client.return_value.download.assert_called_once_with(["file04"])
        last = len(self.content) - 1
        self.assertEqual([call.kwargs["headers"]["Range"] for call in self.probe.call_args_list],
                         ["bytes=0-0", f"bytes={last}-{last}"])
        self.assertTrue(self.task["aria2_video_sizes"][self.key]["confirmed"])
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertFalse(self.part.exists())
        self.assertIn("CRC64 校验通过，已安全发布", self.output.getvalue())
        self.assertNotIn("PRIVATE_", self.output.getvalue() + self.stderr.getvalue() + json.dumps(self.task))
        self.plugin.add_uri.assert_called_once()

    def test_multipart_refuses_changed_metadata_and_hides_signed_url_on_probe_errors(self):
        self.prepare_multipart()
        for updates in ({"pdir_fid": "other"}, {"file_name": "other.mp4"}, {"fid": "other"},
                        {"md5": "b"*32}, {"size": 1}):
            with self.subTest(updates=updates), patch.dict(self.item, updates):
                self.plugin.run(copy.deepcopy(self.task), account=self.account)
                self.probe.assert_not_called()
        self.probe.side_effect = OSError("PRIVATE_URL PRIVATE_COOKIE")
        self.plugin.run(self.task, account=self.account)
        self.probe.assert_called_once()
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), self.content)
        self.assertIn("分片 CRC64 未通过或无法核对", self.output.getvalue())
        self.assertNotIn("PRIVATE_", self.output.getvalue() + self.stderr.getvalue() + json.dumps(self.task))

    def test_multipart_crc_mismatch_leaves_original_file_untouched(self):
        self.prepare_multipart()
        with patch("scripts.recover_aria2_tls.file_crc64", return_value=1234) as crc:
            self.plugin.run(self.task, account=self.account)
        crc.assert_called_once()
        self.assertNotIn("aria2_video_sizes", self.task)
        self.assertEqual(self.part.read_bytes(), self.content)
        self.assertFalse(self.target.exists())

    def test_missing_folder_identity_or_account_never_authorizes_multipart_probes(self):
        self.account.savepath_fid = {}
        task = copy.deepcopy(self.task)
        self.plugin.run(task, account=self.account)
        self.assertNotIn("md5", task["aria2_tracking"]["file04"])
        self.account.savepath_fid = {"/cartoon": "folder"}
        self.prepare_multipart()
        self.account.cookie = ""
        self.plugin.run(self.task, account=self.account)
        self.client.assert_not_called()
        self.probe.assert_not_called()
        self.assertTrue(self.part.exists())
        self.assertFalse(self.target.exists())

    def test_hardlinked_file_is_not_eligible_for_recovery(self):
        self.submit()
        alias = self.folder / "other.part"
        alias.hardlink_to(self.part)
        self.plugin.run(self.task, account=self.account)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.part.samefile(alias))
        self.assertNotIn("正在校验", self.output.getvalue())

    def test_unverified_download_metadata_never_supplies_a_digest(self):
        for updates in ({"md5": "0"*32}, {"md5": "g"*32}, {"md5": None}, {"size": 1},
                        {"file_name": "other.mkv"}, {"path": "/other/" + self.name},
                        {"pdir_fid": "other"}, {"omit_fid": True}):
            with self.subTest(updates=updates), patch.dict(self.item, updates):
                if self.item.get("omit_fid"):
                    self.item.pop("fid")
                task = copy.deepcopy(self.task)
                self.plugin.run(task, account=self.account)
                self.assertNotIn("md5", task["aria2_tracking"]["file04"])
        self.task["aria2_pending"]["file04"]["path"] = "/cartoon/nested/" + self.name
        self.assertNotIn("md5", self.submit())

    def test_unknown_removed_or_inexact_gid_never_publishes(self):
        self.submit()
        error = self.missing["error"]
        for reply in ({}, {"result": {"status": "removed"}}, {"result": {"status": "missing"}},
                      {"result": {"status": "removed"}, "error": error}, {"error": dict(error, code=True)},
                      {"error": dict(error, message="GID 123 is not found PRIVATE_RPC")}):
            with self.subTest(reply=reply):
                self.plugin._make_rpc_request = Mock(return_value=reply)
                task = copy.deepcopy(self.task)
                self.plugin.run(task, account=self.account)
                self.assertNotIn("aria2_video_sizes", task)
                self.assertFalse(self.target.exists())
                self.assertEqual(self.part.read_bytes(), self.content)
                self.plugin._make_rpc_request.assert_called_once()
        self.assertNotIn("PRIVATE_", self.output.getvalue())

    def test_untrusted_or_cancelled_receipt_and_secondary_downloads_are_not_recovered(self):
        self.submit()
        for change in ({"partial": False}, {"stage": ".qas-" + "0"*32 + ".part"}, {"md5": None},
                       {"cancelled": True}, {"path": "/other/" + self.name}, {"size": 1}):
            with self.subTest(change=change):
                task = copy.deepcopy(self.task)
                task["aria2_tracking"]["file04"].update(change)
                self.plugin.run(task, account=self.account)
                self.assertNotIn("aria2_video_sizes", task)
                self.assertFalse(self.target.exists())
        for field in ("aria2_tls_failures", "aria2_video_sizes"):
            task = copy.deepcopy(self.task)
            task[field] = {self.key: {"cancelled": True, "name": self.name}}
            self.plugin.run(task, account=self.account)
            self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), self.content)
        self.assertNotIn("正在校验", self.output.getvalue())

    def test_local_conflicts_and_same_size_corruption_are_preserved(self):
        self.submit()
        for filename in (self.name, self.name + ".aria2", self.part.name + ".aria2", "测试剧.S01E4.mp4"):
            with self.subTest(filename=filename):
                existing = self.folder / filename
                existing.write_bytes(b"existing")
                task = copy.deepcopy(self.task)
                self.plugin.run(task, account=self.account)
                self.assertNotIn("aria2_video_sizes", task)
                self.assertEqual(self.part.read_bytes(), self.content)
                self.assertEqual(existing.read_bytes(), b"existing")
                existing.unlink()
        corrupted = self.content[:-1] + b"!"
        self.part.write_bytes(corrupted)
        self.plugin.run(self.task, account=self.account)
        self.assertIn("与网盘 MD5 不符", self.output.getvalue())
        self.assertFalse(self.target.exists())
        self.assertEqual(self.part.read_bytes(), corrupted)

    def test_incomplete_or_conflicting_queue_prevents_recovery(self):
        self.submit()
        for queue, reply in (("aria2.tellActive", {}),
                             ("aria2.tellWaiting", {"result": [{"status": "paused", "files": [
                                 {"path": "/downloads/cartoon/测试剧.S01E4.mp4"}]}]}),
                             ("aria2.tellActive", {"result": [{"status": "active", "files": [
                                 {"path": "/downloads/cartoon/" + self.part.name}]}]}),
                             ("aria2.tellStopped", {"result": [{"status": "removed", "gid": self.gid, "files": []}]})):
            with self.subTest(queue=queue, reply=reply):
                self.plugin._make_rpc_request.side_effect = lambda method, params: (
                    reply if method == queue else self.rpc(method, params))
                self.plugin.run(copy.deepcopy(self.task), account=self.account)
                self.assertEqual(self.part.read_bytes(), self.content)
                self.assertFalse(self.target.exists())

    def test_rechecks_cancellation_file_identity_and_control_file_after_hashing(self):
        self.submit()
        for change in ("removed", "mtime", "control", "target"):
            def rpc(method, params):
                if method == "aria2.tellStatus" and params[1] == ["status"]:
                    if change == "removed":
                        return {"result": {"status": "removed"}}
                    if change == "mtime":
                        os.utime(self.part, (10, self.part.stat().st_mtime - 10))
                    if change == "control":
                        (self.folder / (self.part.name + ".aria2")).touch()
                    if change == "target":
                        self.target.write_bytes(b"original")
                return self.rpc(method, params)
            with self.subTest(change=change):
                self.plugin._make_rpc_request.side_effect = rpc
                task = copy.deepcopy(self.task)
                self.plugin.run(task, account=self.account)
                self.assertNotIn("aria2_video_sizes", task)
                self.assertEqual(self.part.read_bytes(), self.content)
                if change == "control":
                    (self.folder / (self.part.name + ".aria2")).unlink()
                if change == "target":
                    self.assertEqual(self.target.read_bytes(), b"original")
                else:
                    self.assertFalse(self.target.exists())


class Aria2TlsRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = root / "cartoon"
        self.folder.mkdir()
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=str(root)))
        self.enterContext(patch("plugins.aria2.time.time", return_value=10000.0))
        self.account = Mock(cookie="PRIVATE_COOKIE", USER_AGENT="test")
        self.account.download.side_effect = lambda ids: ({"code": 0, "data": [
            {"fid": ids[0], "download_url": "https://example.invalid/download"}]}, "")
        self.plugin = Aria2()
        self.plugin.is_active = True
        self.plugin.add_uri = Mock(return_value="e" * 16)
        self.name = "测试剧.S01E108.mp4"
        self.key = "/downloads/cartoon/测试剧.s01e108"
        self.path = f"/cartoon/{self.name}"
        self.latest = {"fid": "file108", "name": self.name, "size": 100}
        self.receipt = dict(self.latest, gid="a" * 16)
        self.tracking = dict(self.receipt, path=self.path, dir="/downloads/cartoon", attempt=0, submitted_at=10000)
        self.task = {"taskname": "测试剧", "savepath": "/cartoon", "addition": {"aria2": {"auto_download": True}}}
        self.failure = {"status": "error", "errorCode": "1", "completedLength": "0",
                        "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
                        "files": [{"path": "/downloads" + self.path, "completedLength": "0"}]}
        self.plugin._make_rpc_request = Mock(return_value={"result": self.failure})

    def prepare_direct(self):
        self.host = "dl-pc-zb-j.drive.quark.cn"
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_STAGE_NEW="1",
                                     QAS_HTTPS_DIRECT_HOSTS="other.pds.quark.cn, " + self.host))
        self.item = dict(fid="file108", file_name=self.name, size=100, md5="AB" * 16,
                         download_url=f"https://{self.host}:443/video?token=PRIVATE_URL")
        self.account.download.side_effect = None
        self.account.download.return_value = ({"code": 0, "data": [self.item]}, "PRIVATE_COOKIE")
        self.tree = Tree()
        self.tree.create_node("root", "root", data={"is_dir": True})
        self.tree.create_node("108", "share-108", parent="root", data={
            "is_dir": False, "fid": "file108", "path": self.path, "size": 100})

    def test_unrenamed_legacy_queue_is_held_before_direct_or_aria_submission(self):
        self.prepare_direct()
        raw = "/cartoon/S01E02 4KHQHDR60FPS-GyWEB.mp4"
        for rule, resource in (("{TASKNAME} S01E{EXX}.{EXT}", ""), ("{TASKNAME}.S02E{E}.{EXT}", "tvmaze:99:s2")):
            with self.subTest(rule=rule):
                task = dict(self.task, replace=rule, resource_id=resource,
                            aria2_pending={"file108": {"path": raw, "size": 100}})
                self.plugin.run(task, account=self.account)
                self.account.download.assert_not_called()
                self.plugin.add_uri.assert_not_called()
                self.assertNotIn("aria2_tls_failures", task)
                self.assertIn("无片名视频", self.output.getvalue())
                self.assertEqual(task["aria2_pending"]["file108"]["path"], raw)

    def test_direct_new_transfer_queues_once_without_aria_or_storing_credentials(self):
        self.prepare_direct()
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        record = self.task["aria2_tls_failures"][self.key]
        self.assertRegex(record["gid"], r"^[a-f0-9]{16}$")
        self.assertEqual(record, dict(self.latest, gid=record["gid"], partial=True, origin="direct",
                                      host=self.host, md5="ab" * 16))
        before = copy.deepcopy(record)
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertEqual(self.task["aria2_tls_failures"], {self.key: before})
        self.assertNotIn("aria2_pending", self.task)
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_video_sizes", self.task)
        self.account.download.assert_called_once_with(["file108"])
        self.plugin.add_uri.assert_not_called()
        log = self.output.getvalue()
        self.assertEqual(log.count("HTTPS已排队"), 1)
        self.assertNotIn("Aria2已提交", log)
        self.assertNotIn("PRIVATE_", json.dumps(self.task) + log)

    def test_direct_larger_video_binds_the_exact_confirmed_smaller_version(self):
        self.prepare_direct()
        old = dict(name="测试剧.S01E108.mkv", size=90, gid="b" * 16)
        self.task["aria2_video_sizes"] = {self.key: dict(old, confirmed=True, fid="older")}
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        record = self.task["aria2_tls_failures"][self.key]
        self.assertEqual(record["origin"], "direct")
        self.assertEqual(record["previous"], old)
        self.assertTrue(self.plugin._tls_history_allows(self.task["aria2_video_sizes"][self.key], record))
        self.plugin.add_uri.assert_not_called()

    def test_direct_mixed_batch_leaves_other_quark_hosts_on_aria2(self):
        self.prepare_direct()
        other = dict(self.item, fid="file109", file_name="测试剧.S01E109.mp4",
                     download_url=f"https://sub.{self.host}/video")
        self.tree.create_node("109", "share-109", parent="root", data={
            "is_dir": False, "fid": other["fid"], "size": other["size"],
            "path": "/cartoon/" + other["file_name"]})
        self.account.download.side_effect = lambda ids: (
            {"code": 0, "data": [self.item if ids == ["file108"] else other]}, "")
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertEqual(set(self.task["aria2_tls_failures"]), {self.key})
        self.assertEqual(set(self.task["aria2_tracking"]), {"file109"})
        self.plugin.add_uri.assert_called_once()
        urls, options = self.plugin.add_uri.call_args.args[0]
        self.assertEqual(urls, [other["download_url"]])
        self.assertEqual(options["out"], other["file_name"] + ".qas.part")
        self.assertEqual(options["check-certificate"], "true")

    def test_direct_backfill_in_same_run_keeps_new_tree_file_eligible(self):
        self.prepare_direct()
        self.task["replace"] = "{TASKNAME}.S01E{EXX}.{EXT}"
        self.task["addition"]["aria2"]["download_existing"] = True
        self.account.savepath_fid = {"/cartoon": "folder"}
        old = dict(self.item, fid="file107", file_name="测试剧.S01E107.mp4")
        self.account.ls_dir.return_value = {"code": 0, "data": {"list": [
            dict(old, dir=False), dict(self.item, dir=False)]}}
        self.account.download.side_effect = lambda ids: (
            {"code": 0, "data": [self.item if ids == ["file108"] else old]}, "")
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.account.ls_dir.assert_called_once_with("folder")
        self.assertEqual(set(self.task["aria2_tls_failures"]), {self.key})
        self.assertEqual(set(self.task["aria2_tracking"]), {"file107"})
        self.plugin.add_uri.assert_called_once()
        self.assertEqual(self.plugin.add_uri.call_args.args[0][1]["out"], old["file_name"] + ".qas.part")

    def test_direct_requires_exact_trusted_https_host_and_consistent_metadata(self):
        self.prepare_direct()
        rejected = [
            f"http://{self.host}/video", f"https://{self.host}:444/video",
            f"https://user@{self.host}/video", f"https://{self.host}@example.invalid/video",
            f"https://{self.host}.invalid/video", f"https://{self.host}\\@example.invalid/video",
            f"https://{self.host}/video\n", f"https://{self.host}/video private",
            "https://example.invalid/video",
        ]
        changes = [{"download_url": url} for url in rejected]
        changes += [{"fid": "other"}, {"file_name": "other.mp4"}, {"size": 99}, {"md5": "g" * 32},
                    {"fid": None}, {"file_name": None}, {"size": None}, {"md5": None}]
        with patch.dict(os.environ, QAS_HTTPS_DIRECT_HOSTS=self.host + ",example.invalid"):
            for change in changes:
                with self.subTest(change=change), patch.dict(self.item, change):
                    for key, value in change.items():
                        if value is None:
                            del self.item[key]
                    task = copy.deepcopy(self.task)
                    self.plugin.run(task, account=self.account, tree=self.tree)
                    self.assertIn("file108", task["aria2_pending"])
                    # 后续运行仅看到旧待办，不能因此把不可信的地址和 Cookie 一并交给 Aria2。
                    self.plugin.run(task, account=self.account)
                    self.assertNotIn("aria2_tls_failures", task)
                    self.assertNotIn("aria2_tracking", task)
                    self.assertIn("file108", task["aria2_pending"])
                    self.plugin.add_uri.assert_not_called()
                    self.assertNotIn("PRIVATE_", json.dumps(task))
        self.assertNotIn("HTTPS已排队", self.output.getvalue())
        self.assertNotIn("PRIVATE_", self.output.getvalue())

    def test_direct_does_not_take_over_paused_legacy_nested_or_retried_transfers(self):
        self.prepare_direct()
        for case in ("disabled", "without_mount", "without_staging", "paused", "legacy", "pending", "nested", "retry"):
            with self.subTest(case=case), patch.dict(os.environ):
                task = copy.deepcopy(self.task)
                tree = copy.deepcopy(self.tree)
                if case == "disabled":
                    os.environ.pop("QAS_HTTPS_DIRECT_HOSTS")
                elif case == "without_mount":
                    os.environ.pop("QAS_ARIA2_LOCAL_DIR")
                elif case == "without_staging":
                    os.environ["QAS_ARIA2_STAGE_NEW"] = "0"
                elif case == "paused":
                    task["addition"]["aria2"]["pause"] = True
                elif case == "nested":
                    tree.get_node("share-108").data["path"] = "/cartoon/nested/" + self.name
                else:
                    entry = {"path": self.path, "size": 100}
                    task["aria2_pending"] = {"file108": entry}
                    if case == "legacy":
                        tree = None
                    elif case == "retry":
                        entry.update(attempt=1, retry_stage=False, retry_after=1, retry_dir="/downloads/cartoon")
                self.plugin.add_uri.reset_mock()
                self.plugin.run(task, account=self.account, tree=tree)
                self.assertNotIn("aria2_tls_failures", task)
                self.plugin.add_uri.assert_called_once()
                options = self.plugin.add_uri.call_args.args[0][1]
                self.assertEqual(options["pause"], "true" if case == "paused" else "false")
                self.assertEqual(options["check-certificate"], "true")

    def test_direct_preserves_existing_files_and_active_downloads(self):
        self.prepare_direct()
        for filename in (self.name, self.name + ".qas.part", self.name + ".qas.part.aria2"):
            with self.subTest(filename=filename):
                path = self.folder / filename
                path.write_bytes(b"x" * 100)
                task = copy.deepcopy(self.task)
                self.plugin.run(task, account=self.account, tree=self.tree)
                self.assertNotIn("aria2_tls_failures", task)
                self.assertEqual(path.read_bytes(), b"x" * 100)
                path.unlink()
        self.task["aria2_tracking"] = {"file108": self.tracking}
        self.plugin._make_rpc_request.return_value = {"result": {"status": "active"}}
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertNotIn("aria2_tls_failures", self.task)
        self.assertEqual(self.task["aria2_tracking"], {"file108": self.tracking})
        self.account.download.assert_not_called()
        self.plugin.add_uri.assert_not_called()

    def test_first_failure_hands_off_to_https_without_aria2_retry(self):
        self.task["aria2_tracking"] = {"file108": self.tracking}
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.task["aria2_tls_failures"], {self.key: self.receipt})
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.assertNotIn("aria2_video_sizes", self.task)
        self.assertIn("后台 HTTPS", self.output.getvalue())
        self.assertNotIn("待重新获取直链", self.output.getvalue())
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_zero_byte_hostname_mismatch_on_managed_download_uses_verified_https(self):
        self.task["aria2_pending"] = {"file108": {"path": self.path, "size": 100}}
        with patch.dict(os.environ, QAS_ARIA2_STAGE_NEW="1"):
            self.plugin.run(self.task, account=self.account)
        options = self.plugin.add_uri.call_args.args[0][1]
        self.assertEqual(options["out"], self.name + ".qas.part")
        self.assertEqual(options["check-certificate"], "true")
        self.failure["errorMessage"] = "SSL/TLS handshake failure: hostname does not match"
        self.failure["files"][0]["path"] += ".qas.part"
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.task["aria2_tls_failures"][self.key],
                         dict(self.receipt, gid="e" * 16, partial=True))
        self.assertIn("证书域名不匹配", self.output.getvalue())
        self.plugin.add_uri.assert_called_once()

    def test_larger_managed_version_binds_smaller_archived_history_on_first_tls_failure(self):
        old = dict(name="测试剧.S01E108.mkv", size=2732215910, gid="b" * 16)
        history = dict(old, confirmed=True, fid="older")
        self.task["aria2_video_sizes"] = {self.key: history.copy()}
        self.task["aria2_pending"] = {"file108": {"path": self.path, "size": 2732354766}}
        with patch.dict(os.environ, QAS_ARIA2_STAGE_NEW="1"):
            self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.plugin.add_uri.call_args.args[0][1]["out"], self.name + ".qas.part")
        self.failure["files"][0]["path"] += ".qas.part"
        self.plugin.run(self.task, account=self.account)
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        receipt = dict(self.receipt, gid="e" * 16, size=2732354766, partial=True, previous=old)
        self.assertEqual(self.task["aria2_tls_failures"], {self.key: receipt})
        self.assertEqual(self.task["aria2_video_sizes"], {self.key: history})
        self.assertTrue(self.plugin._tls_history_allows(history, receipt))
        self.assertIn("后台 HTTPS", self.output.getvalue())
        self.plugin.add_uri.assert_called_once()

    def test_larger_tls_recovery_needs_an_exact_current_binding(self):
        old = dict(name="测试剧.S01E108.mkv", size=90, gid="b" * 16)
        history = dict(old, confirmed=True)
        managed = dict(self.receipt, partial=True)
        bound = dict(managed, previous=old)
        for changed in ({"size": 100}, {"size": 101}, {"size": 0}, {"size": None}, {"gid": "bad"},
                        {"gid": bound["gid"]}, {"name": "测试剧.S01E107.mkv"}, {"name": "测试剧.S01E108.srt"}):
            with self.subTest(changed=changed):
                other = dict(old, **changed)
                self.assertFalse(self.plugin._tls_history_allows(dict(other, confirmed=True),
                                                                 dict(managed, previous=other)))
        for previous in (None, {}, old, dict(history, cancelled=True), dict(history, size=85),
                         dict(history, name=self.name), dict(history, gid="f" * 16)):
            self.assertFalse(self.plugin._tls_history_allows(previous, bound))
        for record in (managed, dict(bound, partial=False), dict(bound, cancelled=True), dict(bound, confirmed=True)):
            self.assertFalse(self.plugin._tls_history_allows(history, record))
        self.task["aria2_video_sizes"] = {self.key: history}
        legacy = dict(managed, failed=True)
        self.task["aria2_tls_failures"] = {self.key: legacy.copy()}
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"], {self.key: legacy})

    def test_larger_tls_handoff_never_binds_around_existing_files(self):
        old = dict(name="测试剧.S01E108.mkv", size=90, gid="b" * 16, confirmed=True)
        self.task["aria2_video_sizes"] = {self.key: old}
        self.failure["files"][0]["path"] += ".qas.part"
        for filename in (old["name"], self.name + ".qas.part", self.name + ".qas.part.aria2"):
            with self.subTest(filename=filename):
                path = self.folder / filename
                path.write_bytes(b"existing")
                tracking = dict(self.tracking, partial=True, attempt=self.plugin._max_refreshes)
                task = dict(self.task, aria2_tracking={"file108": tracking})
                self.plugin.run(task, account=self.account)
                self.assertNotIn("previous", task["aria2_tls_failures"][self.key])
                self.assertEqual(path.read_bytes(), b"existing")
                path.unlink()

    def test_managed_download_requires_consistent_sizes_and_no_control_file(self):
        part = self.folder / (self.name + ".qas.part")
        part.write_bytes(b"x" * 100)
        for done, control in ((99, False), (100, True)):
            task = dict(self.task, aria2_tracking={"file108": dict(self.tracking, partial=True)})
            if control:
                Path(str(part) + ".aria2").touch()
            status = dict(status="complete", totalLength="100", completedLength=str(done),
                          files=[dict(path="/downloads/cartoon/" + part.name, completedLength="100")])
            self.plugin._make_rpc_request.return_value = {"result": status}
            self.plugin.run(task, account=self.account)
            self.assertNotIn("aria2_video_sizes", task)
            self.assertFalse((self.folder / self.name).exists())
            self.assertEqual(part.read_bytes(), b"x" * 100)

    def test_ineligible_handoff_preserves_bounded_retry(self):
        for change in ("bad_gid", "unknown_size", "nested", "paused", "cancelled", "confirmed", "not_writable",
                       "missing_folder"):
            with self.subTest(change=change):
                task = copy.deepcopy(self.task)
                record = self.tracking.copy()
                if change == "bad_gid":
                    record["gid"] = "bad"
                if change == "unknown_size":
                    record["size"] = None
                if change == "nested":
                    record["path"] = "/cartoon/nested/" + self.name
                if change == "paused":
                    task["addition"]["aria2"]["pause"] = True
                if change in ("cancelled", "confirmed"):
                    task["aria2_video_sizes"] = {self.key: {change: True}}
                if change == "missing_folder":
                    self.folder.rmdir()
                task["aria2_tracking"] = {"file108": record}
                with patch("plugins.aria2.os.access", return_value=change != "not_writable"):
                    self.plugin.run(task, account=self.account)
                self.assertNotIn("aria2_tls_failures", task)
                retry = task["aria2_pending"]["file108"]
                self.assertEqual(retry["attempt"], 1)
                self.assertTrue(retry["tls_retry"])

    def test_upgrade_uses_existing_stage_retry(self):
        stage = ".qas-" + "1" * 32 + ".part"
        self.task["aria2_pending_upgrades"] = {self.key: dict(self.tracking, stage=stage)}
        self.failure["files"][0]["path"] = "/downloads/cartoon/" + stage
        self.plugin.run(self.task, account=self.account)
        self.assertNotIn("aria2_tls_failures", self.task)
        self.assertTrue(self.task["aria2_pending"]["file108"]["retry_stage"])
        self.assertTrue(self.task["aria2_pending"]["file108"]["tls_retry"])

    def test_duplicate_is_not_resubmitted_even_after_https_failed(self):
        for state in ({}, {"attempted_at": 9900.0}, {"attempted_at": 9900.0, "failed": True}):
            receipt = dict(self.receipt, **state)
            self.task["aria2_tls_failures"] = {self.key: receipt.copy()}
            self.task["aria2_pending"] = {"file108": {"path": self.path, "size": 100}}
            self.plugin.run(self.task, account=self.account)
            self.assertNotIn("aria2_pending", self.task)
            self.assertEqual(self.task["aria2_tls_failures"], {self.key: receipt})
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_larger_version_waits_for_pending_or_running_recovery(self):
        larger = {"path": "/cartoon/测试剧.S01E108.mkv", "size": 200}
        self.task["aria2_pending"] = {"file108": {"path": self.path, "size": 100}, "new": larger.copy()}
        self.task["aria2_tls_failures"] = {self.key: self.receipt}
        for state in ({}, {"attempted_at": 9900.0}):
            self.receipt.update(state)
            self.plugin.run(self.task, account=self.account)
            self.assertEqual(self.task["aria2_pending"], {"new": larger})
            self.plugin.add_uri.assert_not_called()
            self.account.download.assert_not_called()
        self.receipt["failed"] = True
        self.plugin.run(self.task, account=self.account)
        self.assertNotIn("aria2_tls_failures", self.task)
        self.account.download.assert_called_once_with(["new"])
        self.plugin.add_uri.assert_called_once()

    def test_manual_latest_rearms_only_exact_failed_or_expired_receipt(self):
        history = {"/downloads/cartoon/测试剧.s01e107": {"gid": "b" * 16, "name": "测试剧.S01E107.mp4", "size": 100}}
        self.task["aria2_video_sizes"] = copy.deepcopy(history)
        for state in ({"attempted_at": 9900.0, "failed": True}, {"attempted_at": 2399.0}):
            failures = {self.key: dict(self.receipt, **state), "other": {"attempted_at": 2000.0, "failed": True}}
            self.task["aria2_tls_failures"] = copy.deepcopy(failures)
            self.plugin.run(self.task, account=self.account)
            self.assertEqual(self.task["aria2_tls_failures"], failures)
            self.plugin.run(self.task, account=self.account, tree=False, manual_latest=self.latest)
            self.assertEqual(self.task["aria2_tls_failures"], {self.key: self.receipt, "other": failures["other"]})
            self.assertEqual(self.task["aria2_video_sizes"], history)
            self.assertNotIn("aria2_pending", self.task)
            self.assertNotIn("aria2_tracking", self.task)
        self.assertIn("重新安排 HTTPS 下载恢复", self.output.getvalue())
        self.plugin._make_rpc_request.assert_not_called()
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()
        self.account.ls_dir.assert_not_called()

    def test_manual_retry_discards_checkpoint_only_after_explicit_failure(self):
        part = self.folder / (".qas-tls-" + "1" * 32 + ".part")
        checkpoint = {"part": part.name, "md5": "b" * 32, "gid": self.receipt["gid"],
                      "fid": self.latest["fid"], "size": self.latest["size"]}
        failed = dict(self.receipt, attempted_at=9900.0, attempt_timeout=7200, failed=True, checkpoint=checkpoint)
        self.task["aria2_tls_failures"] = {self.key: failed}
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"][self.key], self.receipt)
        self.assertFalse(part.exists())

        part.write_bytes(b"partial")
        interrupted = dict(self.receipt, attempted_at=1000.0, attempt_timeout=7200, checkpoint=checkpoint)
        self.task["aria2_tls_failures"] = {self.key: interrupted}
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"][self.key], dict(self.receipt, checkpoint=checkpoint))

        self.task["aria2_tls_failures"][self.key].update(failed=True, resumed=True)
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"][self.key], self.receipt)
        self.assertEqual(part.read_bytes(), b"partial")
        self.task["aria2_tls_failures"][self.key] = dict(
            self.receipt, checkpoint=checkpoint, attempted_at=9900.0, attempt_timeout=7200,
            failed=True, resumed=True, resume_ready=True, retry_count=2, retry_after=10100.0)
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"][self.key], dict(self.receipt, checkpoint=checkpoint))
        self.assertEqual(part.read_bytes(), b"partial")
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_manual_does_not_rearm_active_mismatched_or_already_present_video(self):
        failed = dict(self.receipt, attempted_at=9900.0, failed=True)
        for change in ({"fid": "another"}, {"size": 101}, {"name": "测试剧.S01E108.mkv"}):
            self.task["aria2_tls_failures"] = {self.key: failed.copy()}
            self.plugin.run(self.task, account=self.account, manual_latest=dict(self.latest, **change))
            self.assertEqual(self.task["aria2_tls_failures"][self.key], failed)
        for state in ({}, {"attempted_at": 2400.0}, {"attempted_at": 9999.0},
                      {"attempted_at": 1000.0, "attempt_timeout": 50000}):
            receipt = dict(self.receipt, **state)
            self.task["aria2_tls_failures"] = {self.key: receipt.copy()}
            self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
            self.assertEqual(self.task["aria2_tls_failures"][self.key], receipt)
        self.task["aria2_tls_failures"] = {self.key: failed.copy()}
        (self.folder / self.name).write_bytes(b"x" * 100)
        self.plugin.run(self.task, account=self.account, manual_latest=self.latest)
        self.assertEqual(self.task["aria2_tls_failures"][self.key], failed)
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()


class Aria2Tests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        output = contextlib.redirect_stdout(self.output)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        self.plugin = Aria2()
        self.plugin.is_active = True
        self.plugin.add_uri = Mock(return_value="accepted-gid")
        self.task = {"taskname": "测试剧", "shareurl": "https://pan.quark.cn/s/test",
                     "savepath": "/追更/测试剧", "addition": {"aria2": {
                         "auto_download": True, "download_subdir": True}}}
        self.account = Mock(cookie="PRIVATE_COOKIE", USER_AGENT="Test UA", nickname="test")
        self.account.savepath_fid = {"/追更/测试剧": "saved-folder"}
        self.account.download.side_effect = lambda fids: ({"code": 0, "data": [
            {"fid": fids[0], "download_url": f"https://download.invalid/{fids[0]}"}]}, "")
        self.account.ls_dir.return_value = {"code": 0, "data": {"list": [
            {"fid": "saved-01", "file_name": "01.mkv", "dir": False},
            {"fid": "saved-02", "file_name": "02.mkv", "dir": False}]}}
        self.tree = Tree()
        self.tree.create_node("root", "root", data={"is_dir": True})
        self.tree.create_node("01", "share-01", parent="root", data={
            "is_dir": False, "fid": "saved-01", "path": "/追更/测试剧/01.mkv"})

    def test_new_transfer_uses_saved_fid_and_download_options(self):
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.account.download.assert_called_once_with(["saved-01"])
        options = self.plugin.add_uri.call_args.args[0][1]
        self.assertEqual(options["dir"], "/downloads/追更/测试剧")
        self.assertEqual(options["out"], "01.mkv")
        self.assertEqual(options["pause"], "false")
        self.assertEqual({key: options[key] for key in (
            "max-connection-per-server", "split", "max-tries", "retry-wait",
            "timeout", "connect-timeout", "lowest-speed-limit")}, {
            "max-connection-per-server": "4", "split": "4", "max-tries": "3", "retry-wait": "5",
            "timeout": "30", "connect-timeout": "15", "lowest-speed-limit": "1024"})
        self.assertIn("Cookie: PRIVATE_COOKIE", options["header"])
        self.assertNotIn("aria2_pending", self.task)
        self.assertIn("GID: accepted-gid", self.output.getvalue())
        self.assertNotIn("PRIVATE_COOKIE", self.output.getvalue())

    def test_pipeline_only_on_first_quark_https_video_submission(self):
        url = "https://dl-pc-zb.drive.quark.cn/video?signature=PRIVATE_SIGNATURE"
        for source, name, entry, enabled in (
            (url, "01.mkv", "/saved/01.mkv", True),
            ("https://DL-PC-SZ.pds.quark.cn:443/file", "02.MP4", {"attempt": 0}, True),
            (url, "01.mkv", {"attempt": 1}, False),
            (url, "01.mkv", {"attempt": 2, "tls_retry": True}, False),
            (url, "01.srt", {}, False),
            ("http://dl.drive.quark.cn/file", "01.mkv", {}, False),
            ("https://dl.drive.quark.cn.example.org/file", "01.mkv", {}, False),
            ("https://other.invalid@dl.drive.quark.cn/file", "01.mkv", {}, False),
            ("https://dl.drive.quark.cn:444/file", "01.mkv", {}, False),
        ):
            with self.subTest(name=name, entry=entry, enabled=enabled):
                self.plugin._submit_file(source, "PRIVATE_COOKIE", "Test UA", entry, name,
                                         "/downloads/cartoon", {}, None, partial=name != "01.srt")
                urls, options = self.plugin.add_uri.call_args.args[0]
                self.assertEqual(urls, [source])
                self.assertEqual(options.get("enable-http-pipelining"), "true" if enabled else None)
                self.assertNotIn("piece-length", options)
                self.assertNotIn("allow-piece-length-change", options)
                if name != "01.srt":
                    connections = "1" if isinstance(entry, dict) and entry.get("tls_retry") else "4"
                    self.assertEqual(options["split"], connections)
                    self.assertEqual(options["max-connection-per-server"], connections)
                    self.assertEqual(options["out"], name + ".qas.part")
                    self.assertEqual(options["dir"], "/downloads/cartoon")
                    self.assertEqual(options["check-certificate"], "true")
        self.assertNotIn("PRIVATE_SIGNATURE", self.output.getvalue())

    def test_jsonrpc_400_distinguishes_evicted_gid_without_logging_server_message(self):
        response = Mock(status_code=400)
        response.json.return_value = {"error": {"code": 1, "message": "GID 123 is not found PRIVATE_COOKIE"}}
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        with patch("plugins.aria2.requests.post", return_value=response):
            self.plugin.run(self.task, account=self.account)
        response.raise_for_status.assert_not_called()
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.assertNotIn("PRIVATE_COOKIE", self.output.getvalue())
        self.assertIn("下载记录已失效", self.output.getvalue())
        self.plugin.add_uri.assert_called_once()

    def test_only_confirmed_zero_byte_tls_io_gets_two_refreshes_and_a_recovery_receipt(self):
        self.tree.get_node("share-01").data["size"] = 100
        self.plugin.add_uri.side_effect = ["a"*16, "b"*16, "c"*16]
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        failure = {"status": "error", "errorCode": "1", "completedLength": "0",
                   "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
                   "files": [{"path": "/downloads/追更/测试剧/01.mkv"}]}
        self.plugin._make_rpc_request = Mock(return_value={"result": failure})
        for attempt in range(3):
            self.task["aria2_tracking"]["saved-01"]["submitted_at"] = 1
            self.plugin.run(self.task, account=self.account)
            self.assertIn("errorMessage", self.plugin._make_rpc_request.call_args.args[1][1])
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.assertNotIn("aria2_video_sizes", self.task)
        self.assertEqual(self.task["aria2_tls_failures"], {
            "/downloads/追更/测试剧/01": {"gid": "c"*16, "fid": "saved-01", "size": 100, "name": "01.mkv"}})
        self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.plugin.add_uri.call_count, 3)
        opts = [c.args[0][1] for c in self.plugin.add_uri.call_args_list]
        self.assertEqual([o["split"] for o in opts], ["4", "4", "1"])
        self.assertNotIn("async-dns", opts[-1])
        self.assertTrue(all(o.get("check-certificate") != "false" for o in opts))
        self.assertIn("TLS 握手", self.output.getvalue())
        self.assertNotIn("PRIVATE_COOKIE", json.dumps(self.task))

    def test_generic_code_one_or_partial_transfer_never_triggers_tls_retry(self):
        for message, received, file_received in (
            ("SSL/TLS handshake failure: certificate verify failed PRIVATE_COOKIE", "0", "0"),
            ("SSL/TLS handshake failure: SSL I/O error", "55", "0"),
            ("SSL/TLS handshake failure: SSL I/O error", "0", "55"),
            ("SSL/TLS handshake failure: SSL I/O error", "0", None),
            ("unexpected error PRIVATE_COOKIE", "0", "0"),
        ):
            with self.subTest(message=message, received=received, file_received=file_received):
                task = copy.deepcopy(self.task)
                self.plugin.add_uri.reset_mock()
                self.plugin.run(task, account=self.account, tree=self.tree)
                detail = {"path": "/downloads/追更/测试剧/01.mkv", "completedLength": file_received}
                status = {"status": "error", "errorCode": "1", "completedLength": received,
                          "errorMessage": message, "files": [detail] if file_received is not None else []}
                self.plugin._make_rpc_request = Mock(return_value={"result": status})
                self.plugin.run(task, account=self.account)
                self.plugin.add_uri.assert_called_once()
                self.assertNotIn("aria2_pending", task)
                self.assertNotIn("aria2_tls_failures", task)
                self.assertNotIn("PRIVATE_COOKIE", self.output.getvalue())

    def test_lost_add_response_is_reconciled_without_submitting_twice(self):
        plugin = Aria2()
        plugin.is_active = True
        plugin._make_rpc_request = Mock(side_effect=[
            {}, {"result": {"status": "active"}}, {"result": {"status": "complete", "totalLength": "12"}}])
        plugin.run(self.task, account=self.account, tree=self.tree)
        proposed = plugin._make_rpc_request.call_args.args[1][1]["gid"]
        self.assertRegex(proposed, r"^[0-9a-f]{16}$")
        self.assertEqual(self.task["aria2_tracking"]["saved-01"]["gid"], proposed)
        self.assertNotIn("PRIVATE_COOKIE", json.dumps(self.task))
        plugin.run(self.task, account=self.account, tree=self.tree)
        plugin.run(self.task, account=self.account)
        self.account.download.assert_called_once()
        self.assertNotIn("aria2_tracking", self.task)
        self.assertIn("提交响应丢失", self.output.getvalue())
        self.assertIn("已确认下载完成", self.output.getvalue())

    def test_active_paused_removed_or_permanent_errors_do_not_restart(self):
        for state in ("removed", "error"):
            with self.subTest(state=state):
                task = copy.deepcopy(self.task)
                self.plugin.add_uri.reset_mock()
                self.plugin._make_rpc_request = Mock()
                self.plugin.run(task, account=self.account, tree=self.tree)
                for status in ("active", "waiting", "paused", state):
                    self.plugin._make_rpc_request.return_value = {"result": {
                        "status": status, "errorCode": "9", "errorMessage": "PRIVATE_COOKIE",
                        "completedLength": "0", "downloadSpeed": "0"}}
                    self.plugin.run(task, account=self.account, tree=self.tree)
                self.assertNotIn("aria2_tracking", task)
                self.assertNotIn("aria2_pending", task)
                self.assertNotIn("aria2_video_sizes", task)
                self.plugin.add_uri.assert_called_once()
                self.assertNotIn("PRIVATE_COOKIE", self.output.getvalue())

    def test_padded_episode_respects_an_old_running_gid_with_unpadded_episode(self):
        self.task["aria2_video_sizes"] = {
            "/downloads/追更/测试剧/测试剧.s01e4": {"gid": "old", "name": "测试剧.S01E4.mkv", "size": 20}}
        self.task["aria2_pending"] = {"f": {"path": "/追更/测试剧/测试剧.S01E04.mp4", "size": 21}}
        self.plugin._make_rpc_request = Mock(return_value={"result": {"status": "active"}})
        self.plugin.run(self.task, account=self.account)
        self.plugin.add_uri.assert_not_called()
        self.assertIn("f", self.task["aria2_pending"])
        self.assertIn("/downloads/追更/测试剧/测试剧.s01e04", self.task["aria2_video_sizes"])

    def test_removed_legacy_gid_drops_the_same_pending_video_even_without_size(self):
        self.task["aria2_video_sizes"] = {
            "/downloads/追更/测试剧/01": {"gid": "old", "name": "01.mkv"}}
        self.task["aria2_pending"] = {"saved-01": "/追更/测试剧/01.mkv"}
        self.plugin._make_rpc_request = Mock(return_value={"result": {"status": "paused"}})
        self.plugin.run(self.task, account=self.account)
        self.assertIn("saved-01", self.task["aria2_pending"])
        self.plugin._make_rpc_request.return_value = {"result": {"status": "removed"}}
        self.plugin.run(self.task, account=self.account)
        self.assertNotIn("aria2_pending", self.task)
        self.plugin.run(self.task, account=self.account)
        self.plugin.add_uri.assert_not_called()
        self.account.download.assert_not_called()

    def test_batch_status_authenticates_each_request_and_handles_individual_errors(self):
        self.tree.create_node("02", "share-02", parent="root", data={
            "is_dir": False, "fid": "saved-02", "path": "/追更/测试剧/02.mkv"})
        self.plugin.add_uri.side_effect = ["first", "second"]
        self.plugin.secret = "SECRET_RPC"
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        response = Mock(status_code=200)
        response.json.return_value = {"result": [
            [{"status": "complete", "totalLength": "10"}],
            {"code": 1, "message": "GID second is not found"}]}
        with patch("plugins.aria2.requests.post", return_value=response) as post:
            self.plugin.run(self.task, account=self.account)
        post.assert_called_once()
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["method"], "system.multicall")
        self.assertEqual(len(body["params"]), 1)
        self.assertEqual([call["params"][:2] for call in body["params"][0]],
                         [["token:SECRET_RPC", "first"], ["token:SECRET_RPC", "second"]])
        self.assertEqual(list(self.task["aria2_video_sizes"]), ["/downloads/追更/测试剧/01"])
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.assertNotIn("SECRET_RPC", self.output.getvalue())

    def test_retry_renewal_is_bounded_even_if_fresh_link_request_fails(self):
        self.plugin._make_rpc_request = Mock(return_value={"result": {"status": "error", "errorCode": "22"}})
        with patch("plugins.aria2.time.time", return_value=100) as now:
            self.plugin.run(self.task, account=self.account, tree=self.tree)
            self.account.download.side_effect = lambda _: ({"code": 1}, "")
            for step in (200, 300, 400):
                now.return_value = step
                self.plugin.run(self.task, account=self.account)
        self.assertEqual(self.account.download.call_count, 3)
        self.plugin.add_uri.assert_called_once()
        self.assertNotIn("aria2_tracking", self.task)
        self.assertNotIn("aria2_pending", self.task)
        self.assertIn("次数已达上限", self.output.getvalue())

    def test_stale_upgrade_does_not_submit_renamed_or_wrong_size_file(self):
        self.task["aria2_pending"] = {"saved-01": {
            "path": "/追更/测试剧/01.mkv", "size": 20, "replaced_video_names": ["01.mp4"]}}
        for name, size in (("01.mkv.qas-fid.bak", 20), ("01.mkv", 10)):
            self.account.download.side_effect = lambda _: ({"code": 0, "data": [{
                "fid": "saved-01", "file_name": name, "size": size,
                "download_url": "https://download.invalid/PRIVATE_URL"}]}, "")
            self.plugin.run(self.task, account=self.account)
        self.plugin.add_uri.assert_not_called()
        self.assertNotIn("PRIVATE_URL", self.output.getvalue())
        self.assertIn("saved-01", self.task["aria2_pending"])

    def test_missing_auto_download_defaults_on_including_partial_options(self):
        self.assertTrue(Aria2.default_task_config["auto_download"])
        for options in ({}, {"save_path": "cartoon"}):
            self.task["addition"]["aria2"] = options
            self.plugin.add_uri.reset_mock()
            self.plugin.run(self.task, account=self.account, tree=self.tree)
            self.plugin.add_uri.assert_called_once()

    def test_enabling_default_does_not_scan_or_submit_old_files_without_new_transfer(self):
        self.task["addition"]["aria2"]["auto_download"] = False
        qas.Config.breaking_change_update({"tasklist": [self.task]})
        self.assertTrue(self.task["addition"]["aria2"]["auto_download"])
        self.plugin.run(self.task, account=self.account, tree=False)
        self.account.ls_dir.assert_not_called()
        self.account.download.assert_not_called()
        self.plugin.add_uri.assert_not_called()

    def test_new_tree_only_submits_videos_by_default(self):
        for index, name in enumerate(("02.MP4", "02.zh.SRT", "poster.jpg", "广告.html",
                                      "电影.nfo", "资源.zip", "video.mp4.exe")):
            self.tree.create_node(name, f"share-extra-{index}", parent="root", data={
                "is_dir": False, "fid": f"saved-extra-{index}", "path": f"/追更/测试剧/{name}"})
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["saved-01"], ["saved-extra-0"]])
        self.assertNotIn("aria2_pending", self.task)

    def test_backfill_scans_nested_folders_but_only_submits_media(self):
        self.task["addition"]["aria2"]["download_existing"] = True
        self.task["addition"]["aria2"]["download_subtitles"] = True
        self.account.ls_dir.side_effect = [
            {"code": 0, "data": {"list": [
                {"fid": "video", "file_name": "01.mkv", "dir": False},
                {"fid": "poster", "file_name": "poster.jpg", "dir": False},
                {"fid": "subdir", "file_name": "字幕", "dir": True}]}},
            {"code": 0, "data": {"list": [
                {"fid": "subtitle", "file_name": "01.zh.ASS", "dir": False},
                {"fid": "advert", "file_name": "广告.txt", "dir": False}]}}]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["video"], ["subtitle"]])
        self.assertEqual([call.args[0] for call in self.account.ls_dir.call_args_list],
                         ["saved-folder", "subdir"])
        self.assertFalse(self.task["addition"]["aria2"]["download_existing"])
        self.assertNotIn("aria2_pending", self.task)

    def test_legacy_retry_queue_prunes_subtitles_and_keeps_unaccepted_video(self):
        self.task["aria2_pending"] = {
            "video": "/追更/测试剧/01.mkv", "subtitle": "/追更/测试剧/01.srt",
            "poster": "/追更/测试剧/poster.jpg", "advert": "/追更/测试剧/广告.url",
            "executable": "/追更/测试剧/video.mp4.exe"}
        self.plugin.is_active = False
        self.plugin.run(self.task, account=self.account, tree=False)
        self.account.download.assert_not_called()
        self.assertEqual(set(self.task["aria2_pending"]), {"video"})
        self.plugin.is_active = True
        self.plugin.add_uri.side_effect = [None, "accepted-video"]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual(self.task["aria2_pending"], {"video": "/追更/测试剧/01.mkv"})
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["video"], ["video"]])
        self.assertNotIn("aria2_pending", self.task)
        self.account.ls_dir.assert_not_called()

    def test_existing_files_without_new_transfer_retry_only_unaccepted_files(self):
        self.task["addition"]["aria2"]["download_existing"] = True
        self.account.ls_dir.return_value["data"]["list"].append(
            {"fid": "subtitle", "file_name": "01.srt", "dir": False})
        self.plugin.add_uri.side_effect = ["accepted-01", None, "accepted-02"]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual(self.task["aria2_pending"], {"saved-02": "/追更/测试剧/02.mkv"})
        self.assertFalse(self.task["addition"]["aria2"]["download_existing"])
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertNotIn("aria2_pending", self.task)
        self.assertEqual(self.account.ls_dir.call_count, 1)
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["saved-01"], ["saved-02"], ["saved-02"]])
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual(self.plugin.add_uri.call_count, 3)

    def test_inactive_connection_keeps_new_transfer_for_next_run(self):
        self.plugin.is_active = False
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.plugin.add_uri.assert_not_called()
        self.assertIn("saved-01", self.task["aria2_pending"])
        self.assertIn("RPC 未连接", self.output.getvalue())
        self.plugin.is_active = True
        self.plugin.run(self.task, account=self.account, tree=False)
        self.plugin.add_uri.assert_called_once()

    def test_failed_listing_preserves_backfill_and_does_not_submit_partial_scan(self):
        self.task["addition"]["aria2"]["download_existing"] = True
        self.task["aria2_pending"] = {"poster": "/追更/测试剧/poster.jpg",
                                      "subtitle": "/追更/测试剧/01.srt", "video": "/追更/测试剧/00.mkv"}
        self.account.ls_dir.side_effect = [
            {"code": 0, "data": {"list": [
                {"fid": "01", "file_name": "01.mkv", "dir": False},
                {"fid": "sub", "file_name": "子目录", "dir": True}]}},
            {"code": 500}]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertTrue(self.task["addition"]["aria2"]["download_existing"])
        self.plugin.add_uri.assert_not_called()
        self.assertEqual(self.task["aria2_pending"], {"video": "/追更/测试剧/00.mkv"})

    def test_partial_download_api_response_does_not_misname_or_drop_files(self):
        self.account.download.return_value = ({"code": 0, "data": []}, "")
        self.account.download.side_effect = None
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.plugin.add_uri.assert_not_called()
        self.assertIn("saved-01", self.task["aria2_pending"])

    def test_subdirectory_failure_retries_only_that_directory(self):
        self.tree.create_node("sub", "share-sub", parent="root", data={
            "is_dir": True, "fid": "saved-sub", "path": "/追更/测试剧/新子目录"})
        self.account.ls_dir.side_effect = [{"code": 500}, {"code": 0, "data": {"list": [
            {"fid": "saved-02", "file_name": "02.mkv", "dir": False},
            {"fid": "saved-subtitle", "file_name": "02.srt", "dir": False},
            {"fid": "poster", "file_name": "poster.jpg", "dir": False}]}}]
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertEqual(self.plugin.add_uri.call_count, 1)
        self.assertFalse(self.task["addition"]["aria2"].get("download_existing", False))
        self.assertEqual(self.task["aria2_pending_dirs"], {"saved-sub": "/追更/测试剧/新子目录"})
        self.plugin.run(self.task, account=self.account, tree=False)
        self.assertEqual([call.args[0] for call in self.account.ls_dir.call_args_list], ["saved-sub", "saved-sub"])
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["saved-01"], ["saved-02"]])
        self.assertNotIn("aria2_pending_dirs", self.task)

    def test_default_directory_is_lowercase_and_source_subfolders_are_flattened(self):
        self.assertEqual(Aria2.default_config["dir"], "/downloads")
        self.assertFalse(Aria2.default_task_config["download_subtitles"])
        self.tree.get_node("share-01").data["path"] = "/追更/测试剧/Season 1/01.mkv"
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        options = self.plugin.add_uri.call_args.args[0][1]
        self.assertEqual((options["dir"], options["out"]), ("/downloads/追更/测试剧", "01.mkv"))

    def test_explicit_save_path_is_respected_without_source_subfolders(self):
        self.tree.get_node("share-01").data["path"] = "/追更/测试剧/Season 1/01.mkv"
        for destination in ("cartoon", "/cartoon/", "custom/movies"):
            with self.subTest(destination=destination):
                self.task["addition"]["aria2"]["save_path"] = destination
                self.plugin.run(self.task, account=self.account, tree=self.tree)
                options = self.plugin.add_uri.call_args.args[0][1]
                self.assertEqual(options["dir"], "/downloads/" + destination.strip("/"))
                self.assertEqual(options["out"], "01.mkv")

    def test_subtitle_download_can_be_explicitly_enabled(self):
        self.task["addition"]["aria2"]["download_subtitles"] = True
        self.task["aria2_pending"] = {"subtitle": "/追更/测试剧/01.srt", "poster": "/追更/测试剧/poster.jpg"}
        self.tree.create_node("subtitle", "share-subtitle", parent="root", data={
            "is_dir": False, "fid": "subtitle-02", "path": "/追更/测试剧/02.ass"})
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertEqual([call.args[0] for call in self.account.download.call_args_list],
                         [["saved-01"], ["subtitle"], ["subtitle-02"]])
        self.assertNotIn("aria2_pending", self.task)

    def test_rename_failure_is_removed_from_queue_even_if_directory_scan_finds_it(self):
        node = self.tree.get_node("share-01")
        node.data["rename_failed"] = True
        self.task["aria2_pending"] = {"saved-01": node.data["path"]}
        self.task["aria2_pending_dirs"] = {"saved-folder": "/追更/测试剧"}
        self.account.ls_dir.return_value["data"]["list"] = [
            {"fid": "saved-01", "file_name": "01.mkv", "dir": False}]
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.account.download.assert_not_called()
        self.assertNotIn("aria2_pending", self.task)
        node.data.update(rename_failed=False, path="/追更/测试剧/测试剧 S01E01.mkv")
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.account.download.assert_called_once_with(["saved-01"])
        self.assertEqual(self.plugin.add_uri.call_args.args[0][1]["out"], "测试剧 S01E01.mkv")

    def test_shared_backfill_only_submits_exact_current_task_and_season_names(self):
        self.task.update(savepath="/cartoon", replace="{TASKNAME} S02E{EXX}.{EXT}")
        self.task["addition"]["aria2"]["download_existing"] = True
        self.account.savepath_fid["/cartoon"] = "shared-folder"
        names = ["测试剧 S02E01.mp4", "另一部 S02E01.mp4", "测试剧场 S02E01.mp4",
                 "测试剧 S01E01.mp4", "测试剧 02.mp4", "01.mp4", "测试剧 S02E02.1080p.mp4"]
        self.account.ls_dir.return_value["data"]["list"] = [
            {"fid": str(index), "file_name": name, "dir": False} for index, name in enumerate(names)]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.account.download.assert_called_once_with(["0"])
        self.assertFalse(self.task["addition"]["aria2"]["download_existing"])

    def test_shared_path_argument_also_filters_other_shared_directories(self):
        self.task["replace"] = "{TASKNAME} S01E{EXX}.{EXT}"
        self.task["addition"]["aria2"]["download_existing"] = True
        self.account.ls_dir.return_value["data"]["list"] = [
            {"fid": "own", "file_name": "测试剧 S01E01.mp4", "dir": False},
            {"fid": "other", "file_name": "另一部 S01E01.mp4", "dir": False}]
        self.plugin.run(self.task, account=self.account, tree=False, shared_path=True)
        self.account.download.assert_called_once_with(["own"])

    def test_shared_pending_directory_scan_does_not_add_other_tasks(self):
        self.task.update(savepath="/cartoon", replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.task["aria2_pending_dirs"] = {"shared-folder": "/cartoon"}
        self.account.ls_dir.return_value["data"]["list"] = [
            {"fid": "own", "file_name": "测试剧 S01E01.mp4", "dir": False},
            {"fid": "other", "file_name": "另一部 S01E01.mp4", "dir": False}]
        self.plugin.run(self.task, account=self.account, tree=False)
        self.account.download.assert_called_once_with(["own"])
        self.assertNotIn("aria2_pending_dirs", self.task)

    def test_new_tree_keeps_known_file_identity_in_shared_directory(self):
        self.task.update(savepath="/cartoon", replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.account.download.assert_called_once_with(["saved-01"])

    def test_persisted_rename_pending_blocks_backfill_and_retry_without_tree(self):
        self.task["rename_pending"] = {"saved-01": {
            "original": "01.mkv", "renamed": "测试剧 S01E01.mkv", "path": "/追更/测试剧"}}
        self.task["aria2_pending"] = {"saved-01": "/追更/测试剧/01.mkv"}
        self.task["addition"]["aria2"]["download_existing"] = True
        self.plugin.run(self.task, account=self.account, tree=False)
        self.account.download.assert_called_once_with(["saved-02"])
        self.assertNotIn("aria2_pending", self.task)
        self.assertIn("saved-01", self.task["rename_pending"])

    def test_disabled_task_logs_and_never_submits(self):
        self.task["addition"]["aria2"]["auto_download"] = False
        self.plugin.run(self.task, account=self.account, tree=self.tree)
        self.assertIn("未开启 auto_download", self.output.getvalue())
        self.plugin.add_uri.assert_not_called()

    def test_runtime_calls_backfill_without_new_transfer_and_persists_state(self):
        self.task["addition"]["aria2"]["download_existing"] = True
        original = copy.deepcopy(self.task)
        self.account.do_save_task.return_value = False
        other_plugin = Mock(is_active=True)
        del other_plugin.task_before
        del other_plugin.task_after
        with patch.object(qas, "CONFIG_DATA", {}), patch.object(qas.Config, "load_plugins", return_value=(
            {"aria2": self.plugin, "other": other_plugin}, {}, {"aria2": Aria2.default_task_config}
        )):
            qas.do_save(self.account, [self.task])
        self.assertEqual(self.plugin.add_uri.call_count, 2)
        other_plugin.run.assert_not_called()
        on_disk = {"tasklist": [copy.deepcopy(original)]}
        qas.Config.merge_task_state(on_disk, original, self.task)
        self.assertFalse(on_disk["tasklist"][0]["addition"]["aria2"]["download_existing"])

    def test_runtime_persists_pending_and_clears_it_after_later_success(self):
        original = copy.deepcopy(self.task)
        self.plugin.is_active = False
        self.account.do_save_task.return_value = self.tree
        with patch.object(qas, "CONFIG_DATA", {}), patch.object(qas.Config, "load_plugins", return_value=(
            {"aria2": self.plugin}, {}, {"aria2": Aria2.default_task_config}
        )):
            qas.do_save(self.account, [self.task])
        on_disk = {"tasklist": [copy.deepcopy(original)]}
        qas.Config.merge_task_state(on_disk, original, self.task)
        self.assertIn("saved-01", on_disk["tasklist"][0]["aria2_pending"])
        before_retry = copy.deepcopy(self.task)
        self.plugin.is_active = True
        self.plugin.run(self.task, account=self.account, tree=False)
        qas.Config.merge_task_state(on_disk, before_retry, self.task)
        self.assertNotIn("aria2_pending", on_disk["tasklist"][0])

    def test_real_http_jsonrpc_accepts_token_and_exposes_rpc_rejection(self):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests_seen.append(body)
                if body["method"] == "aria2.getVersion":
                    payload = {"result": {"version": "1.37.0"}}
                else:
                    payload = {"error": {"code": 1, "message": "rejected"}}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict("os.environ", {"NO_PROXY": "127.0.0.1"}):
                plugin = Aria2(host_port=f"127.0.0.1:{server.server_port}", secret="PRIVATE_RPC", dir="/Downloads")
                plugin.run(self.task, account=self.account, tree=self.tree)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        self.assertTrue(plugin.is_active)
        self.assertEqual([r["method"] for r in requests_seen], ["aria2.getVersion", "aria2.addUri"])
        self.assertEqual(requests_seen[1]["params"][0], "token:PRIVATE_RPC")
        self.assertIn("RPC 未接受", self.output.getvalue())
        self.assertNotIn("PRIVATE_RPC", self.output.getvalue())
        self.assertNotIn("PRIVATE_COOKIE", self.output.getvalue())
        self.assertIn("saved-01", self.task["aria2_pending"])


class DownloadDefaultsMigrationTests(unittest.TestCase):
    def test_upgrade_enables_all_existing_and_pending_tasks_once(self):
        configured = {"auto_download": False, "save_path": "cartoon", "pause": True, "download_subtitles": False}
        data = {"discovery": {"savepath": "/cartoon", "auto_download": False},
                "tasklist": [{"addition": {"aria2": copy.deepcopy(configured)}}, {},
                             {"addition": {"aria2": {"auto_download": True}}}],
                "pending_subscriptions": [{"task": {"addition": {"aria2": {"auto_download": False}}}}]}
        qas.Config.breaking_change_update(data)
        self.assertTrue(data["discovery"]["auto_download"])
        self.assertEqual(data["tasklist"][0]["addition"]["aria2"],
                         {**configured, "auto_download": True})
        self.assertNotIn("download_existing", data["tasklist"][1]["addition"]["aria2"])
        self.assertNotIn("download_existing", data["tasklist"][2]["addition"]["aria2"])
        self.assertEqual(data["pending_subscriptions"][0]["task"]["addition"]["aria2"], {"auto_download": True})
        data["tasklist"][0]["addition"]["aria2"]["auto_download"] = False
        data["discovery"]["auto_download"] = False
        after = copy.deepcopy(data)
        qas.Config.breaking_change_update(data)
        self.assertEqual(data, after)


if __name__ == "__main__":
    unittest.main()
