import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
with contextlib.redirect_stdout(io.StringIO()):
    import run as web
from app import download_review as review


class DownloadReviewTests(unittest.TestCase):
    def setUp(self):
        self.task = {"taskname": "样片 (2020)", "savepath": "/cartoon"}
        self.config = {"tasklist": [self.task], "plugins": {"aria2": {"host_port": "example.invalid",
                                                                     "secret": "private-key"}}}
        self.record = {"gid": "ab" * 8, "size": 500, "name": "样片 (2020).S04E22.mkv", "fid": "private-fid"}
        self.task["aria2_tracking"] = {"f": self.record}
        self.runs = []
        self.addCleanup(review._samples.clear)

    def report(self):
        return review.download_review(self.config, self.runs, web._https_state)

    def log(self, *lines, **fields):
        self.runs.insert(0, {"id": "1" * 32, "trigger": "downloads", "status": "succeeded",
                             "created_at": "2026-12-30T10:18:10+00:00", "logs": lines, **fields})

    def test_auth_required_and_config_failures_are_safe(self):
        with web.app.test_client() as client, patch.object(web, "is_login", return_value=False) as login, \
                patch.object(web.Config, "read_json") as read:
            self.assertEqual(client.get("/api/download-review").status_code, 401)
            read.assert_not_called()
            login.return_value = True
            read.side_effect = OSError("private-key")
            response = client.get("/api/download-review")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private-key", response.get_data(as_text=True))

    def test_read_only_no_downloader_secrets(self):
        status = {"status": "active", "completedLength": "301", "totalLength": "500",
                  "downloadSpeed": "17", "connections": "2",
                  "errorMessage": "https://example.invalid/?token=private"}
        with web.app.test_client() as client, patch.object(web, "is_login", return_value=True), \
                patch.object(web.Config, "read_json", return_value=self.config), \
                patch.object(web, "get_run_manager") as manager, \
                patch.object(review.Aria2, "_make_rpc_request", return_value={"result": status}) as request:
            manager.return_value.download_logs.return_value = []
            result = client.get("/api/download-review")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            row, = result.get_json()["data"]["items"]
            self.assertEqual((row["state"], row["speed"], row["done"], row["total"]), ("active", 17, 301, 500))
            self.assertEqual(row["connections"], 2)
            self.assertIsNone(row["connection_limit"])
            self.assertIn("connections", review._fields)
            self.assertNotRegex(json.dumps(row), "private|https://|abababab")
            request.assert_called_once_with("aria2.tellStatus", [self.record["gid"], review._fields])
            manager.return_value.start.assert_not_called()

    def test_slow_upgrade_reports_only_live_connection_shortage(self):
        self.task["aria2_pending_upgrades"] = self.task.pop("aria2_tracking")
        self.record.update(slow_since=500.5, slow_limit=3, stage=".qas-" + "a" * 32 + ".part")
        data = {"status": "active", "connections": "1", "downloadSpeed": "275000", "completedLength": "300"}
        with patch.object(review, "_query", return_value={self.record["gid"]: {"result": data}}), \
                patch.object(review.time, "time", return_value=600):
            for action, expected in (("checking", "观察"), ("reconnected", "已请求补充连接"),
                                     ("cooldown", "冷却"), ("deferred", "暂缓")):
                self.record["speed_recovery"] = action
                row, = self.report()["items"]
                self.assertEqual((row["state"], row["connections"], row["connection_limit"]), ("active", 1, 3))
                self.assertEqual(row["name"], self.record["name"])
                self.assertIn("低速且连接数不足", row["note"])
                self.assertIn(expected, row["note"])
            self.record["speed_recovery"] = "https://example.invalid/?token=private"
            self.assertNotRegex(json.dumps(self.report()), "private|https://|[a]{32}")
            self.record["speed_recovery"] = "cooldown"
            for change in ({"connections": "3"}, {"downloadSpeed": str(1024 * 1024)},
                           {"completedLength": "500"}, {"downloadSpeed": None}):
                with patch.dict(data, change):
                    self.assertEqual(self.report()["items"][0]["note"], "")

    def test_missing_connections_are_not_zero_or_historical_evidence(self):
        self.record.update(slow_since=1, slow_limit=4, speed_recovery="checking")
        data = {"status": "active", "downloadSpeed": "0", "completedLength": "32"}
        with patch.object(review, "_query", return_value={self.record["gid"]: {"result": data}}):
            for count in (None, False, -1, "https://example.invalid/?token=private"):
                data["connections"] = count
                row, = self.report()["items"]
                self.assertIsNone(row["connections"])
                self.assertIsNone(row["connection_limit"])
                self.assertNotIn("连接", row["note"])
            data["connections"] = "0"
            row, = self.report()["items"]
            self.assertEqual((row["state"], row["connections"]), ("idle", 0))
            self.assertIn("暂无活动连接", row["note"])
            for status in ("paused", "complete", "removed", "waiting", "error"):
                data.update(status=status, errorCode="5")
                row, = self.report()["items"]
                self.assertIsNone(row["connections"])
                self.assertIsNone(row["connection_limit"])
            self.assertIn("下载速度低于下限", row["note"])
            self.task.pop("aria2_tracking")
            self.log("Aria2下载: 下载中，已接收 32 字节，当前 17 B/s " + self.record["name"])
            row, = self.report()["items"]
            self.assertIsNone(row["connections"])
            self.assertEqual(row["state"], "unknown")

    def test_no_uri_diagnostic_requires_exact_reason_without_returning_rpc_text(self):
        data = {"status": "error", "errorCode": "1", "errorMessage": "No URI available."}
        with patch.object(review, "_query", return_value={self.record["gid"]: {"result": data}}):
            self.assertIn("errorMessage", review._fields)
            row, = self.report()["items"]
            self.assertIn("下载连接全部中断", row["note"])
            self.assertNotIn("No URI", row["note"])
            data["errorCode"] = "2"
            self.assertNotIn("中断", self.report()["items"][0]["note"])
            data.update(errorCode="1", errorMessage="No URI available. https://example.invalid/?token=private")
            row, = self.report()["items"]
            self.assertNotRegex(row["note"], "中断|private|https://")
        self.task.pop("aria2_tracking")
        self.log("Aria2下载: 下载失败（错误码 1，下载连接全部中断）" + self.record["name"])
        self.assertIn("下载连接全部中断", self.report()["items"][0]["note"])
        self.task["aria2_pending"] = {"f": self.record}
        row, = self.report()["items"]
        self.assertEqual((row["state"], row["note"]), ("pending", "等待提交下载"))
        self.task["aria2_pending"]["f"] = {"path": "/cartoon/" + self.record["name"], "attempt": 1}
        row, = self.report()["items"]
        self.assertEqual((row["state"], row["note"]), ("pending", "等待重新获取直链"))

    def test_stalled_only_after_continuous_observation_and_resets(self):
        data = {"status": "active", "downloadSpeed": "0", "completedLength": "0"}
        with patch.object(review, "_query", return_value={self.record["gid"]: {"result": data}}), \
                patch.object(review.time, "monotonic") as clock:
            for t in range(0, 181, 30):
                clock.return_value = t
                self.assertEqual(self.report()["items"][0]["state"], "stalled" if t == 180 else "idle")
            data["completedLength"] = "1"
            self.assertEqual(self.report()["items"][0]["state"], "idle")
            clock.return_value = 380
            self.assertEqual(self.report()["items"][0]["state"], "idle")
            data["downloadSpeed"] = "99"
            self.assertEqual(self.report()["items"][0]["state"], "active")

    def test_active_only_when_rpc_confirms(self):
        name = self.record["name"]
        self.log(f"Aria2下载: 下载中，已接收 301 字节，当前 17 B/s {name}")
        with patch.object(review, "_query", return_value={}) as query:
            self.assertTrue(self.report()["warning"])
            for state, expected in (("complete", "verifying"), ("removed", "cancelled"), ("error", "failed"),
                                    ("waiting", "waiting"), ("paused", "paused"), ("other", "unknown")):
                query.return_value = {self.record["gid"]: {"result": {"status": state}}}
                self.assertEqual(self.report()["items"][0]["state"], expected)
            self.task.pop("aria2_tracking")
            self.assertEqual(self.report()["items"][0]["state"], "unknown")
            self.log(f"Aria2下载: 下载记录已失效，保留已有文件，停止跟踪 {name}")
            with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=folder):
                (Path(folder) / "cartoon").mkdir()
                (Path(folder) / "cartoon" / (name + ".qas.part")).write_bytes(b"partial")
                row, = self.report()["items"]
                self.assertEqual((row["state"], row["task"]), ("unknown", self.task["taskname"]))
                self.assertIn(".qas.part", row["note"])
                self.assertIsNone(row["speed"])
            self.log(f"Aria2下载: 已确认下载完成 {name}")
            self.assertEqual(self.report()["items"][0]["state"], "confirmed")

    def test_mixed_history_and_receipts(self):
        self.task.pop("aria2_tracking")
        self.task.update(aria2_video_sizes={"1": dict(self.record, confirmed=True, transport="https"),
                                            "2": {"name": "旧版.mkv", "size": 4}},
                         aria2_pending={"2": "/cartoon/待提交.mp4"},
                         aria2_tls_failures={"3": {"name": "失败.mp4", "failed": True}})
        self.log("Aria2下载: 下载失败（错误码 1，原因）旧失败.mp4",
                 "Aria2下载: 已确认下载完成 https://example.invalid/secret.mp4",
                 "Aria2下载: 已取消，停止跟踪 取消.mp4")
        with patch.object(review, "_query") as query:
            items = self.report()["items"]
            query.assert_not_called()
        self.assertEqual([v["state"] for v in items], ["pending", "failed", "failed", "recovered", "cancelled"])
        self.assertEqual(items[3]["done"], 500)

    def test_current_https_progress(self):
        self.task.pop("aria2_tracking")
        self.task["aria2_tls_failures"] = {"name": dict(self.record, size=2097152, origin="direct")}
        self.log("已下载 50.00% · 1.00 MiB / 2.00 MiB · 15.0 KiB/s", trigger="https_recovery",
                 status="running", query=self.record["name"])
        row, = review.download_review(self.config, self.runs, lambda *_: "attempted")["items"]
        self.assertEqual((row["state"], row["done"], row["speed"]), ("active", 1048576, 15360))
