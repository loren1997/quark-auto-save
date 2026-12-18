import contextlib
from copy import deepcopy
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import quark_auto_save as qas
from plugins.aria2 import Aria2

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
        self.assertEqual(web.download_summary(), {"local": "未配置", "tracking": 1, "pending": 1, "tls_failures": 0})
        os.environ["QAS_ARIA2_LOCAL_DIR"] = self.path
        self.assertEqual(web.download_summary()["local"], "不可用")
        os.environ["QAS_ARIA2_LOCAL_DIR"] = str(Path(self.path).parent)
        self.assertEqual(web.download_summary()["local"], "可读写")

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
