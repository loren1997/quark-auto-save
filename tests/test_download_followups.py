import contextlib
from copy import deepcopy
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import quark_auto_save as qas
from plugins.aria2 import Aria2
from scripts import recover_aria2_tls as tls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
with contextlib.redirect_stdout(io.StringIO()):
    import run as web


class DownloadFollowupTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(folder) / "config.json")
        self.enterContext(patch.object(web, "CONFIG_PATH", self.path))
        self.enterContext(patch.dict(os.environ, {"PLUGIN_FLAGS": "", "QAS_CHECK_DOWNLOADS": "1"}, clear=True))
        self.enterContext(patch.object(sys, "argv", ["quark_auto_save.py", self.path]))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.manager = self.enterContext(patch.object(web, "get_run_manager")).return_value
        self.enterContext(patch.object(Aria2, "get_version", return_value=True))
        self.statuses = self.enterContext(patch.object(Aria2, "statuses_by_gid"))
        self.add = self.enterContext(patch.object(Aria2, "add_uri", return_value="new"))
        self.download = self.enterContext(patch.object(qas.Quark, "download", return_value=(
            {"code": 0, "data": [{"download_url": "https://example.invalid/video", "fid": "f"}]}, "")))
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected network")))
        self.task = {
            "taskname": "测试", "shareurl": "fixture", "savepath": "/cartoon", "runweek": [],
            "addition": {"aria2": {"auto_download": True, "download_existing": True}},
            "aria2_tracking": {"f": {"fid": "f", "name": "测试.mp4", "dir": "/downloads/cartoon",
                                     "gid": "old", "size": 20, "path": "/cartoon/测试.mp4", "submitted_at": 1}},
            "aria2_pending": {"unrelated": "/cartoon/其他.mp4"},
            "aria2_pending_dirs": {"dir": "/cartoon/other"},
        }
        self.config = {"tasklist": [self.task], "cookie": ["fixture"],
                       "plugins": {"aria2": {"dir": "/downloads", "host_port": "localhost:6800", "secret": "fixture"}}}
        qas.Config.write_json(self.path, self.config)

    def test_download_summary_exposes_counts_and_local_access_only(self):
        self.assertEqual(web.download_summary(), {
            "local": "未配置", "tracking": 1, "pending": 1, "tls_failures": 0,
            "tls_pending": 0, "tls_attempted": 0, "tls_failed": 0, "tls_closed": 0, "tls_inactive": 0,
        })
        os.environ["QAS_ARIA2_LOCAL_DIR"] = self.path
        self.assertEqual(web.download_summary()["local"], "不可用")
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(Path(self.path).parent)
        self.assertEqual(web.download_summary()["local"], "可读写")

    def test_download_summary_separates_recovery_states_without_exposing_receipts(self):
        self.prepare_tls()
        self.task["aria2_tls_failures"].update({
            "legacy": dict(self.receipt, attempted_at=1),
            "claimed": dict(self.receipt, attempted_at=1, attempt_timeout=7200, checkpoint={"fid": "f"}),
            "delayed": dict(self.receipt, attempted_at=1, attempt_timeout=7200, checkpoint={"fid": "f"},
                            retry_after=4102444800),
            "failed": dict(self.receipt, attempted_at=1, attempt_timeout=7200, failed=True),
            "cancelled": dict(self.receipt, cancelled=True),
            "replaced": dict(self.receipt, failed=True),
            "invalid": None,
        })
        self.task["aria2_video_sizes"] = {"replaced": {"confirmed": True}}
        qas.Config.write_json(self.path, self.config)
        self.assertEqual(web.download_summary(), {
            "local": "可读写", "tracking": 0, "pending": 1, "tls_failures": 8,
            "tls_pending": 3, "tls_attempted": 1, "tls_failed": 1, "tls_closed": 2, "tls_inactive": 1,
        })
        self.assertEqual(qas.Config.read_json(self.path), self.config)
        self.task["addition"]["aria2"]["pause"] = True
        qas.Config.write_json(self.path, self.config)
        self.assertEqual(web.download_summary()["tls_pending"], 0)

    def test_tls_exhaustion_persists_a_receipt_but_does_not_repeat_monitor_forever(self):
        self.task["aria2_tracking"]["f"]["attempt"] = 2
        qas.Config.write_json(self.path, self.config)
        self.statuses.return_value = {"old": {"result": {
            "status": "error", "errorCode": "1", "completedLength": "0",
            "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
            "files": [{"path": "/downloads/cartoon/测试.mp4"}]}}}
        qas.main()
        self.assertEqual(web.download_summary()["tls_failures"], 1)
        self.assertEqual(web.download_summary()["tracking"], 0)
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        self.assertEqual(saved["aria2_tls_failures"]["/downloads/cartoon/测试"]["gid"], "old")
        self.assertNotIn("aria2_tls_failures", web.editable_config({"tasklist": [saved]})["tasklist"][0])
        web.run_download_monitor()
        self.manager.start.assert_not_called()
        self.download.assert_not_called()

    def prepare_tls(self):
        root = Path(self.path).resolve().parent
        self.folder = root / "cartoon"
        self.folder.mkdir()
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(root)
        self.key = "/downloads/cartoon/测试"
        self.gid = "fedcba9876543210"
        self.task.pop("aria2_tracking")
        self.receipt = {"name": "测试.mp4", "fid": "f", "gid": self.gid, "size": 20}
        self.task["aria2_tls_failures"] = {self.key: self.receipt}
        qas.Config.write_json(self.path, self.config)

    def test_monitor_recovers_one_persisted_tls_error_and_keeps_pending_history(self):
        self.prepare_tls()
        self.task["aria2_pending"] = {str(i): f"/cartoon/其他{i}.mp4" for i in range(83)}
        qas.Config.write_json(self.path, self.config)
        web.run_download_monitor()
        self.manager.start.assert_called_once_with({}, trigger="https_recovery")
        self.manager.reset_mock()
        os.environ["QAS_RECOVER_TLS"] = "1"
        content = b"v" * 20
        status = {"gid": self.gid, "status": "error", "errorCode": "1", "completedLength": "0",
                  "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
                  "files": [{"path": self.key + ".mp4", "completedLength": "0"}]}

        def reply(method, params=None):
            if method == "aria2.tellStatus":
                self.assertEqual(params[0], self.gid)
                return {"result": status}
            self.assertIn(method, ("aria2.getVersion", "aria2.tellActive", "aria2.tellWaiting", "aria2.tellStopped"))
            return {"result": {"aria2.getVersion": {"version": "1.36.0"}, "aria2.tellStopped": [status]}.get(method, [])}

        self.download.return_value = ({"code": 0, "data": [{
            "download_url": "https://example.drive.quark.cn/file", "fid": "f", "pdir_fid": "parent",
            "file_name": "测试.mp4", "size": 20, "md5": hashlib.md5(content, usedforsecurity=False).hexdigest()}]}, "")
        with patch.object(tls.Aria2, "_make_rpc_request", side_effect=reply), \
                patch.object(tls.Quark, "get_fids", return_value=[{"file_path": "/cartoon", "fid": "parent"}]), \
                patch.object(tls.requests, "get") as get, patch.object(qas, "do_save") as save:
            stream = get.return_value.__enter__.return_value
            stream.status_code, stream.headers = 200, {"Content-Length": "20"}
            stream.iter_content.return_value = [content]
            qas.main()
            web.run_download_monitor()
            get.assert_called_once()
            save.assert_not_called()
        self.assertEqual((self.folder / "测试.mp4").read_bytes(), content)
        self.assertEqual(web.download_summary()["tls_failures"], 0)
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        self.assertTrue(saved["aria2_video_sizes"][self.key]["confirmed"])
        self.assertEqual(saved["aria2_video_sizes"][self.key]["transport"], "https")
        for field in ("aria2_pending", "aria2_pending_dirs", "savepath", "addition"):
            self.assertEqual(saved[field], self.task[field])
        self.manager.start.assert_not_called()
        self.add.assert_not_called()

    def test_direct_transfer_receipt_reaches_worker_and_updates_original_run(self):
        from treelib import Tree
        self.prepare_tls()
        self.task.pop("aria2_tls_failures")
        self.task.pop("aria2_pending")
        self.task.pop("aria2_pending_dirs")
        self.task["addition"]["aria2"]["download_existing"] = False
        os.environ.update(QAS_HTTPS_DIRECT_HOSTS="dl-pc-zb-j.drive.quark.cn", QAS_ARIA2_STAGE_NEW="1")
        content = b"x" * 20
        item = dict(fid="f", pdir_fid="parent", file_name="测试.mp4", size=20,
                    download_url="https://dl-pc-zb-j.drive.quark.cn/video?token=private",
                    md5=hashlib.md5(content, usedforsecurity=False).hexdigest())
        self.download.return_value = ({"code": 0, "data": [item]}, "session=private")
        tree = Tree()
        tree.create_node("root", "root", data={"is_dir": True})
        tree.create_node("file", "file", parent="root", data={
            "is_dir": False, "fid": "f", "path": "/cartoon/测试.mp4", "size": 20})
        plugin = Aria2(**self.config["plugins"]["aria2"])
        with contextlib.redirect_stdout(io.StringIO()) as capture:
            plugin.run(self.task, account=qas.Quark("fixture"), tree=tree)
        logs = [{"text": s} for s in capture.getvalue().splitlines()]
        self.assertNotIn("private", capture.getvalue() + str(self.task))
        qas.Config.write_json(self.path, self.config)
        self.assertEqual(web.run_download_results(logs)[0]["state"], "pending")
        self.assertEqual(web.download_summary()["tls_failures"], 0)
        self.assertEqual(web.download_summary()["direct"]["pending"], 1)
        web.run_download_monitor()
        self.manager.start.assert_called_once_with({}, trigger="https_recovery")
        def reply(method, params=None):
            return {"result": {"version": "1.36.0"} if method == "aria2.getVersion" else []}

        with patch.object(tls.Aria2, "_make_rpc_request", side_effect=reply) as rpc, \
                patch.object(tls.Quark, "get_fids", return_value=[{"file_path": "/cartoon", "fid": "parent"}]), \
                patch.object(tls.requests, "get") as get:
            stream = get.return_value.__enter__.return_value
            stream.status_code = 200
            stream.headers = {"Content-Length": str(len(content))}
            stream.iter_content.return_value = [content]
            self.assertTrue(qas.recover_tls_download(self.path), sys.stdout.getvalue())
            self.assertEqual([c.args[0] for c in rpc.call_args_list],
                             ["aria2.getVersion"] + ["aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"] * 2)
        self.add.assert_not_called()
        self.assertEqual((self.folder / "测试.mp4").read_bytes(), content)
        outcome, = web.run_download_results(logs)
        self.assertEqual(outcome["state"], "confirmed")
        self.assertTrue(outcome["direct"])
        self.assertIsNone(qas.next_tls_recovery(qas.Config.read_json(self.path)))

    def test_first_handshake_failure_can_handoff_even_with_a_duplicate_pending_entry(self):
        self.prepare_tls()
        del self.task["aria2_tls_failures"]
        self.task["aria2_tracking"] = {"f": dict(self.receipt, dir="/downloads/cartoon",
                                                 path="/cartoon/测试.mp4", submitted_at=1)}
        self.task["aria2_pending"]["f"] = {"path": "/cartoon/测试.mp4", "size": 20}
        qas.Config.write_json(self.path, self.config)
        self.statuses.return_value = {self.gid: {"result": {
            "status": "error", "errorCode": "1", "completedLength": "0",
            "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
            "files": [{"path": self.key + ".mp4", "completedLength": "0"}]}}}
        qas.main()
        saved = qas.Config.read_json(self.path)
        self.assertEqual(qas.next_tls_recovery(saved)[2], self.receipt)
        self.assertEqual(saved["tasklist"][0]["aria2_pending"], {"unrelated": "/cartoon/其他.mp4"})
        self.add.assert_not_called()

    def test_interrupted_legacy_receipt_gets_only_one_size_aware_attempt(self):
        self.prepare_tls()
        self.receipt.update(attempted_at=1000.0, size=3 * 1024**3, failed=True)
        self.assertIsNone(qas.next_tls_recovery(self.config))
        self.receipt.pop("failed")
        qas.Config.write_json(self.path, self.config)
        with patch.object(tls, "recover", side_effect=tls.RecoveryError("停止")) as recover:
            self.assertFalse(qas.recover_tls_download(self.path))
            saved = qas.Config.read_json(self.path)
            receipt = saved["tasklist"][0]["aria2_tls_failures"][self.key]
            self.assertGreater(receipt["attempt_timeout"], 8 * 3600)
            self.assertGreater(recover.call_args.kwargs["deadline"], qas.time.monotonic() + 8 * 3600)
            receipt.pop("failed")
            self.assertIsNone(qas.next_tls_recovery(saved))
            self.assertTrue(qas.recover_tls_download(self.path))
            recover.assert_called_once()

    def test_interrupted_bound_checkpoint_is_reclaimed_only_once(self):
        self.prepare_tls()
        binding = {"part": ".qas-tls-" + "1" * 32 + ".part", "gid": self.gid,
                   "fid": "f", "md5": "a" * 32, "size": 20}

        def interrupted(config, gid, download, *, before_publish, deadline, checkpoint, remember, check_current):
            if checkpoint is None:
                remember(binding)
            else:
                self.assertEqual(checkpoint, binding)
            raise SystemExit(1)

        with patch.object(tls, "recover", side_effect=interrupted) as recover:
            for attempt in range(2):
                self.assertIsNotNone(qas.next_tls_recovery(qas.Config.read_json(self.path)))
                with self.assertRaises(SystemExit):
                    qas.recover_tls_download(self.path)
            self.assertIsNone(qas.next_tls_recovery(qas.Config.read_json(self.path)))
            self.assertEqual(recover.call_count, 2)

    def test_recovery_failure_is_claimed_once_and_does_not_leak_exception(self):
        self.prepare_tls()
        with patch.object(tls, "recover", side_effect=RuntimeError("secret text")) as recover, \
                contextlib.redirect_stdout(io.StringIO()) as logs:
            self.assertFalse(qas.recover_tls_download(self.path))
            self.assertTrue(qas.recover_tls_download(self.path))
            recover.assert_called_once()
            self.assertNotIn("secret text", logs.getvalue())
        saved = qas.Config.read_json(self.path)["tasklist"][0]["aria2_tls_failures"][self.key]
        self.assertTrue(saved["failed"])
        self.assertIn("attempted_at", saved)
        web.run_download_monitor()
        self.manager.start.assert_not_called()
        self.add.assert_not_called()

    def test_network_resume_waits_and_stops_after_two_delayed_attempts(self):
        self.prepare_tls()
        binding = {"part": ".qas-tls-" + "2" * 32 + ".part", "gid": self.gid,
                   "fid": "f", "md5": "a" * 32, "size": 20}

        def timeout(*args, checkpoint, remember, **kwargs):
            if checkpoint is None:
                remember(binding)
            else:
                self.assertEqual(checkpoint, binding)
            raise tls.TransportError("网络中断")

        with patch.object(tls, "recover", side_effect=timeout) as recover:
            for delay in (120, 600, None):
                start = qas.time.time()
                self.assertFalse(qas.recover_tls_download(self.path))
                current = qas.Config.read_json(self.path)
                row = current["tasklist"][0]["aria2_tls_failures"][self.key]
                self.assertIsNone(qas.next_tls_recovery(current))
                self.assertTrue(row["resume_ready"])
                self.assertEqual(row["checkpoint"], binding)
                if delay:
                    self.assertGreaterEqual(row["retry_after"], start + delay)
                    self.assertEqual(web.download_summary()["tls_pending"], 1)
                    self.assertTrue(qas.recover_tls_download(self.path))
                    row["retry_after"] = 0
                    qas.Config.write_json(self.path, current)
                    self.assertIsNotNone(qas.next_tls_recovery(current))
                else:
                    self.assertTrue(row["failed"])
                    self.assertNotIn("retry_after", row)
            self.assertEqual(recover.call_count, 3)

    def test_confirmed_smaller_history_requires_exact_upgrade_binding(self):
        self.prepare_tls()
        self.receipt.update(partial=True)
        old = {"name": "测试.mkv", "size": 19, "gid": "1" * 16}
        self.task["aria2_video_sizes"] = {self.key: dict(old, confirmed=True)}
        self.assertIsNone(qas.next_tls_recovery(self.config))
        self.receipt["previous"] = old
        self.assertIsNotNone(qas.next_tls_recovery(self.config))
        self.receipt["failed"] = True
        self.assertEqual(web.tls_recovery_counts(self.config)["tls_failed"], 1)
        self.receipt.pop("failed")
        self.task["aria2_video_sizes"][self.key]["cancelled"] = True
        self.assertIsNone(qas.next_tls_recovery(self.config))

    def test_config_changes_while_streaming_prevent_publication(self):
        self.prepare_tls()

        def change(config, gid, download, *, before_publish, deadline, checkpoint, remember, check_current):
            current = qas.Config.read_json(self.path)
            self.assertIsNone(qas.next_tls_recovery(current))
            current["tasklist"][0]["addition"]["aria2"]["save_path"] = "changed"
            qas.Config.write_json(self.path, current)
            before_publish()
            self.fail("recovery should stop before publishing")

        with patch.object(tls, "recover", side_effect=change):
            self.assertFalse(qas.recover_tls_download(self.path))
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        self.assertEqual(saved["addition"]["aria2"]["save_path"], "changed")
        self.assertNotIn("aria2_video_sizes", saved)
        self.assertTrue(saved["aria2_tls_failures"][self.key]["failed"])

    def prepare_replacement(self):
        self.prepare_tls()
        self.receipt.update(failed=True, checkpoint={"fid": "f", "gid": self.gid})
        self.replacement = {"path": "/cartoon/测试.mp4", "size": 21, "replaced_video_names": ["测试.mp4"]}
        self.task["aria2_pending"]["newfile"] = self.replacement
        self.download.return_value = ({"code": 0, "data": [{
            "download_url": "https://example.invalid/video", "fid": "newfile", "file_name": "测试.mp4", "size": 21}]}, "")
        qas.Config.write_json(self.path, self.config)

    def test_failed_tls_releases_only_the_verified_replacement(self):
        self.prepare_replacement()
        web.run_download_monitor()
        self.manager.start.assert_called_once_with({}, trigger="downloads")
        qas.main()
        self.download.assert_called_once_with(["newfile"])
        self.add.assert_called_once()
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        self.assertNotIn("aria2_tls_failures", saved)
        self.assertEqual(saved["aria2_pending"], {"unrelated": "/cartoon/其他.mp4"})
        self.assertEqual(saved["aria2_pending_dirs"], self.task["aria2_pending_dirs"])
        self.assertEqual(saved["aria2_tracking"]["newfile"]["gid"], "new")
        self.assertEqual(saved["aria2_tracking"]["newfile"]["size"], 21)
        self.assertNotIn("checkpoint", saved["aria2_tracking"]["newfile"])

    def test_replacement_failure_preserves_pending_without_repeated_monitor_work(self):
        self.prepare_replacement()
        for missing in ("fid", "file_name", "size"):
            with self.subTest(missing=missing):
                qas.Config.write_json(self.path, self.config)
                self.download.reset_mock()
                item = self.download.return_value[0]["data"][0]
                with patch.dict(item):
                    del item[missing]
                    qas.main()
                    qas.main()
                web.run_download_monitor()
                self.download.assert_called_once_with(["newfile"])
                self.add.assert_not_called()
                self.manager.start.assert_not_called()
                saved = qas.Config.read_json(self.path)["tasklist"][0]
                self.assertEqual(saved["aria2_tls_failures"][self.key], self.receipt)
                self.assertTrue(saved["aria2_pending"]["newfile"]["tls_replacement_attempted"])

    def test_replacement_requires_failed_receipt_unique_larger_version_and_same_folder(self):
        self.prepare_replacement()
        for mapping, options in (
                (self.receipt, {"failed": False}), (self.receipt, {"cancelled": True}),
                (self.receipt, {"confirmed": True}), (self.receipt, {"gid": "invalid"}),
                (self.replacement, {"size": 20}), (self.replacement, {"cancelled": True}),
                (self.replacement, {"path": "/other/测试.mp4"}), (self.replacement, {"path": "/cartoon/其他.mp4"}),
                (self.replacement, {"replaced_video_names": []}),
                (self.replacement, {"replaced_video_names": ["其他.mp4"]}),
                (self.task["addition"]["aria2"], {"pause": True}),
                (self.task["addition"]["aria2"], {"auto_download": False}),
                (self.task["addition"]["aria2"], {"save_path": "other"}),
                (self.task, {"aria2_video_sizes": {self.key: {"cancelled": True}}}),
                (self.task, {"aria2_pending_upgrades": {self.key: {}}}),
                (self.task, {"aria2_tracking": {"another": {"name": "测试.mkv"}}}),
                (self.task["aria2_pending"], {"second": self.replacement.copy()}),
                (os.environ, {"QAS_ARIA2_LOCAL_DIR": ""}), (os.environ, {"PLUGIN_FLAGS": "-aria2"})):
            with self.subTest(options=options), patch.dict(mapping, options):
                self.assertFalse(any(retries for _, retries in qas.download_followups(self.config)))

    def test_larger_replacement_arriving_during_recovery_stops_old_publication(self):
        self.prepare_tls()
        published = []

        def change(config, gid, download, *, before_publish, **kwargs):
            current = qas.Config.read_json(self.path)
            current["tasklist"][0]["aria2_pending"]["newfile"] = {
                "path": "/cartoon/测试.mkv", "size": 21, "replaced_video_names": ["测试.mp4"]}
            qas.Config.write_json(self.path, current)
            self.assertEqual(list(qas.download_followups(current)), [])
            before_publish()
            published.append(gid)

        with patch.object(tls, "recover", side_effect=change), contextlib.redirect_stdout(io.StringIO()) as logs:
            self.assertFalse(qas.recover_tls_download(self.path))
        self.assertEqual(published, [])
        self.assertIn("停止发布旧版", logs.getvalue())
        saved = qas.Config.read_json(self.path)
        self.assertNotIn("aria2_video_sizes", saved["tasklist"][0])
        self.assertTrue(saved["tasklist"][0]["aria2_tls_failures"][self.key]["failed"])
        self.assertEqual(list(next(qas.download_followups(saved))[1]), ["newfile"])

    def test_recovery_rejects_unrelated_history_paused_disabled_and_conflicting_tasks(self):
        self.prepare_tls()
        for options in ({"pause": True}, {"auto_download": False}):
            with patch.dict(self.task["addition"]["aria2"], options):
                self.assertIsNone(qas.next_tls_recovery(self.config))
        for fields in ({"aria2_tls_failures": {}, "aria2_video_sizes": {self.key: self.receipt}},
                       {"aria2_pending_upgrades": {self.key: {}}}, {"aria2_tracking": {"f": {}}},
                       {"aria2_pending": {"f": "测试.mp4"}}, {"aria2_video_sizes": {self.key: {"cancelled": True}}}):
            with patch.dict(self.task, fields):
                self.assertIsNone(qas.next_tls_recovery(self.config))
        for env in ({"PLUGIN_FLAGS": "-aria2"}, {"QAS_ARIA2_LOCAL_DIR": ""}):
            with patch.dict(os.environ, env):
                self.assertIsNone(qas.next_tls_recovery(self.config))

    def test_monitor_ignores_outstanding_jobs_and_unrelated_pending(self):
        for state in ("waiting", "paused", "active"):
            self.statuses.return_value = {"old": {"result": {"status": state}}}
            web.run_download_monitor()
            self.statuses.assert_called_with(["old"], ["status"])
        self.statuses.reset_mock()
        self.task["addition"]["aria2"]["auto_download"] = False
        qas.Config.write_json(self.path, self.config)
        web.run_download_monitor()
        self.task["addition"]["aria2"]["auto_download"] = True
        self.task.pop("aria2_tracking")
        qas.Config.write_json(self.path, self.config)
        web.run_download_monitor()
        self.statuses.assert_not_called()
        self.manager.start.assert_not_called()

    def test_scheduled_transfer_is_not_swallowed_by_a_slow_download_check(self):
        self.manager.start.return_value = (False, {"trigger": "downloads"})
        with patch.object(web, "scheduler") as scheduler:
            web.run_python(["script", self.path])
            scheduler.add_job.assert_called_once()
            self.assertEqual(scheduler.add_job.call_args.args, (web.run_python, "date"))
            self.assertEqual(scheduler.add_job.call_args.kwargs["args"], [["script", self.path]])

    def test_completed_and_cancelled_are_recorded_without_submitting_more(self):
        for state in ("complete", "removed", "missing"):
            with self.subTest(state=state):
                qas.Config.write_json(self.path, self.config)
                self.manager.reset_mock()
                response = ({"error": {"code": 1, "message": "GID old is not found"}} if state == "missing" else
                            {"result": {"status": state, "totalLength": "20"}})
                self.statuses.return_value = {"old": response}
                web.run_download_monitor()
                self.manager.start.assert_called_once_with({}, trigger="downloads")
                with patch.object(qas, "do_save") as save, patch.object(qas, "do_sign") as sign:
                    qas.main()
                save.assert_not_called()
                sign.assert_not_called()
                self.add.assert_not_called()
                self.download.assert_not_called()
                saved = qas.Config.read_json(self.path)["tasklist"][0]
                self.assertNotIn("aria2_tracking", saved)
                self.assertEqual("aria2_video_sizes" in saved, state == "complete")
                for field in ("aria2_pending", "aria2_pending_dirs", "addition", "shareurl"):
                    self.assertEqual(saved[field], self.task[field])

    def test_transient_error_renews_only_its_own_link_and_persists_gid(self):
        self.statuses.return_value = {"old": {"result": {"status": "error", "errorCode": "2"}}}
        qas.main()
        self.download.assert_called_once_with(["f"])
        self.add.assert_called_once()
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        self.assertEqual(saved["aria2_tracking"]["f"]["gid"], "new")
        self.assertEqual(saved["aria2_tracking"]["f"]["attempt"], 1)
        self.assertEqual(saved["aria2_pending"], self.task["aria2_pending"])

    def test_due_retries_only_and_no_unmounted_stage(self):
        record = self.task.pop("aria2_tracking")["f"]
        record.update(attempt=1, retry_stage=False, retry_after=1, retry_dir=record["dir"])
        self.task["aria2_pending"].update(f=record, future=dict(record, retry_after=10**11),
                                          old={"path": "/cartoon/foo.mp4", "attempt": 1},
                                          staged=dict(record, retry_stage=True))
        qas.Config.write_json(self.path, self.config)
        web.run_download_monitor()
        self.manager.start.assert_called_once_with({}, trigger="downloads")
        qas.main()
        self.download.assert_called_once_with(["f"])
        saved = qas.Config.read_json(self.path)["tasklist"][0]
        expected = deepcopy(self.task["aria2_pending"])
        expected.pop("f")
        self.assertEqual(saved["aria2_pending"], expected)
        self.assertEqual(saved["aria2_tracking"]["f"]["attempt"], 1)
