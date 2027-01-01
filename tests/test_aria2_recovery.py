import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from plugins.aria2 import Aria2


class Aria2RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.plugin = Aria2()
        self.gid = "a" * 16
        self.name = "我们生活在南京 (2026).S01E02.mp4"
        self.stage = ".qas-" + "a" * 32 + ".part"
        self.directory = "/downloads/cartoon"
        self.record = dict(gid=self.gid, name=self.name, stage=self.stage, fid="file",
                           path="/cartoon/" + self.name, dir=self.directory, size=6786731471)
        self.path = self.directory + "/" + self.stage
        self.url = "https://dl-pc-zb-j.drive.quark.cn/test?new"
        self.status = dict(status="active", connections="1", totalLength="6786731471",
                           completedLength="1226833920", downloadSpeed="395209",
                           files=[dict(path=self.path, uris=[dict(status="used", uri=self.url[:-3] + "old")])])
        self.item = dict(file_name=self.name, fid="file", size=6786731471, download_url=self.url)
        self.account = Mock()
        self.account.download.return_value = (dict(code=0, data=[self.item]), "")
        self.options = {"split": "4", "max-connection-per-server": "4", "out": self.stage,
                        "dir": self.directory, "check-certificate": "true", "max-download-limit": "0"}
        self.responses = {"aria2.getOption": self.options, "aria2.tellStatus": self.status,
                          "aria2.getGlobalOption": {"max-overall-download-limit": "0"},
                          "aria2.changeUri": [0, 3]}
        self.rpc = self.plugin._make_rpc_request = Mock(
            side_effect=lambda method, params=None: {"result": self.responses[method]})
        self.clock = self.enterContext(patch("plugins.aria2.time.time", return_value=1000))

    def poll(self):
        self.plugin._poll_download(self.record, self.directory, {}, {self.gid: {"result": self.status}},
                                   account=self.account)

    def test_sustained_slow_replenishes_only_lost_connections_and_keeps_gid(self):
        self.poll()
        self.clock.return_value += 89
        self.poll()
        self.account.download.assert_not_called()
        self.clock.return_value += 1
        self.poll()
        self.rpc.assert_called_with("aria2.changeUri", [self.gid, 1, [], [self.url] * 3, 0])
        self.assertEqual(self.record["speed_recovery"], "reconnected")
        self.assertEqual(self.record["gid"], self.gid)
        self.assertNotIn(self.url, str(self.record))
        self.clock.return_value += 120
        self.poll()
        self.assertEqual(self.record["speed_recovery"], "cooldown")
        self.account.download.assert_called_once()
        self.status.update(downloadSpeed="2024000")
        self.poll()
        self.assertNotIn("slow_since", self.record)
        self.assertNotIn("speed_recovery", self.record)

    def test_global_certificate_setting_when_aria2_136_omits_task_option(self):
        self.options.pop("check-certificate")
        self.responses["aria2.getGlobalOption"]["check-certificate"] = "true"
        self.record["slow_since"] = 500
        self.poll()
        self.rpc.assert_called_with("aria2.changeUri", [self.gid, 1, [], [self.url] * 3, 0])

    def test_explicit_disabled_or_unknown_certificate_setting_blocks_refresh(self):
        for local, default in (("false", "true"), (None, "false"), (None, None)):
            with self.subTest(local=local, default=default):
                self.options.pop("check-certificate", None)
                if local is not None:
                    self.options["check-certificate"] = local
                self.responses["aria2.getGlobalOption"] = {"max-overall-download-limit": "0"}
                if default is not None:
                    self.responses["aria2.getGlobalOption"]["check-certificate"] = default
                self.record.update(slow_last=0, slow_since=500)
                self.poll()
                self.account.download.assert_not_called()
                self.assertEqual(self.record["speed_recovery"], "deferred")

    def test_never_touches_paused_full_nearly_finished_or_limited(self):
        for values in ({"connections": "4"}, {"status": "paused"}, {"completedLength": "6786731469"},
                       {"totalLength": "45000000"}, {"downloadSpeed": "1111111"}):
            with self.subTest(values=values), patch.dict(self.status, values):
                self.record["slow_since"] = 500
                self.poll()
        self.record["slow_since"] = 500
        with patch.dict(self.options, {"max-download-limit": "400000"}):
            self.poll()
        self.record["slow_since"] = 500
        self.responses["aria2.getGlobalOption"]["max-overall-download-limit"] = "500000"
        self.poll()
        self.account.download.assert_not_called()

    def test_identity_change_or_pause_during_refresh_prevents_uri_add(self):
        for values in ({"fid": "other"}, {"file_name": "other.mp4"}, {"size": 7},
                       {"download_url": "https://other.drive.quark.cn/test"},
                       {"download_url": "https://example.org/test"}, {}):
            with self.subTest(values=values), patch.dict(self.item, values):
                self.record.update(slow_since=500, slow_last=0, slow_attempts=0)
                self.responses["aria2.tellStatus"] = dict(self.status, status="paused") if not values else self.status
                self.poll()
                self.assertEqual(self.record["speed_recovery"], "deferred")
        self.assertFalse(any(c.args[0] == "aria2.changeUri" for c in self.rpc.call_args_list))

    def test_no_uri_keeps_both_files_and_retries_only_a_matching_path(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / self.stage
        control = directory / (self.stage + ".aria2")
        path.write_bytes(b"partial")
        control.write_bytes(b"control")
        pending = {}
        self.status.update(status="error", errorCode="1", errorMessage="No URI available.")
        statuses = {self.gid: {"result": self.status}}
        self.plugin._poll_download(self.record, self.directory, pending, statuses, path)
        entry = pending["file"]
        self.assertEqual(entry["stage"], path.name)
        self.assertNotEqual(entry["resume_gid"], self.gid)
        self.assertEqual(path.read_bytes(), b"partial")
        self.assertEqual(control.read_bytes(), b"control")
        for message in ("unknown", "certificate check failed"):
            self.status.update(errorMessage=message)
            pending.clear()
            self.plugin._poll_download(self.record, self.directory, pending, statuses, path)
            self.assertFalse(pending)
        self.status.update(errorMessage="No URI available.", files=[{"path": "/downloads/wrong.mp4"}])
        with self.assertRaises(ValueError):
            self.plugin._poll_download(self.record, self.directory, pending, statuses, path)
        self.assertFalse(pending)

    def test_partial_without_control_or_conflicting_writer_must_not_be_reused(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / self.stage
        path.write_bytes(b"partial")
        with self.assertRaises((ValueError, OSError)):
            self.plugin._retry_download(self.record, {}, path)
        self.assertEqual(path.read_bytes(), b"partial")
        self.responses["aria2.tellWaiting"] = []
        self.responses["aria2.tellActive"] = [copy.deepcopy(self.status)]
        self.assertTrue(self.plugin._stage_in_use(self.path))
