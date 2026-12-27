from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from scripts import recover_aria2_tls as tls


class RecoveryTransportTests(unittest.TestCase):
    @staticmethod
    def response(http_status, **body):
        response = tls.requests.Response()
        response.status_code = http_status
        response._content = json.dumps(body).encode()
        return response

    def test_cloud_reads_retry_transient_errors_without_reusing_bad_response(self):
        client = tls.Quark("token=private")
        client.deadline = tls.time.monotonic() + 60
        with patch.object(tls.requests, "request") as request, patch.object(tls.time, "sleep") as sleep, \
                patch("sys.stderr", new_callable=io.StringIO) as logs, patch("sys.stdout", new_callable=io.StringIO) as out:
            request.side_effect = [
                tls.requests.Timeout("private"),
                self.response(502, code=123, message="private", data=[{"download_url": "private"}]),
                self.response(200, code=0, data=[{"fid": "source"}]),
            ]
            data, _ = client.download(["source"])
            self.assertEqual(data["data"], [{"fid": "source"}])
            self.assertEqual(sleep.call_args_list, [call(0.5), call(1.0)])
            self.assertEqual(request.call_count, 3)
            for attempt in request.call_args_list:
                self.assertTrue(attempt.kwargs["verify"])
                self.assertFalse(attempt.kwargs["allow_redirects"])
                self.assertEqual(attempt.kwargs["json"], {"fids": ["source"]})
            self.assertIn("夸克下载信息读取（网络请求异常", logs.getvalue())
            self.assertIn("HTTP=502，业务码=123", logs.getvalue())
            self.assertNotIn("private", logs.getvalue() + out.getvalue())

    def test_cloud_directory_retry_limit_and_stage_diagnostics(self):
        client = tls.Quark("token=private")
        client.deadline = tls.time.monotonic() + 60
        for read, stage in ((lambda: client.get_fids(["/cartoon"]), "夸克保存目录定位"),
                            (lambda: client.ls_dir("folder"), "夸克目录列表读取")):
            with self.subTest(stage=stage), patch.object(tls.requests, "request") as request, \
                    patch.object(tls.time, "sleep") as sleep, patch("sys.stderr", new_callable=io.StringIO) as logs:
                request.return_value = self.response(503, status=503, code=201, message="private")
                with self.assertRaisesRegex(tls.RecoveryError, stage + "失败.*HTTP=503，状态=503，业务码=201") as err:
                    read()
                self.assertEqual(request.call_count, 3)
                self.assertEqual(sleep.call_args_list, [call(0.5), call(1.0)])
                self.assertNotIn("private", logs.getvalue() + str(err.exception))

    def test_cloud_denials_and_malformed_codes_are_never_retried_or_logged_raw(self):
        client = tls.Quark("token=private")
        client.deadline = tls.time.monotonic() + 60
        limited = self.response(503, code=1)
        limited.headers["Retry-After"] = "60"
        for response in (self.response(401, code=1), self.response(403, code=1),
                         self.response(429, code=1), self.response(503, status=429, code=1),
                         limited, self.response(503, code="429"),
                         self.response(503, code=403), self.response(500, code=1, message="登录失败 private"),
                         self.response(500, code=1, message="访问频繁 private"),
                         self.response(200, status=403, code=0), self.response(200, code=False),
                         self.response(200, status="private", code="private", message="private")):
            with self.subTest(http=response.status_code), patch.object(tls.requests, "request", return_value=response) as request, \
                    patch.object(tls.time, "sleep") as sleep:
                with self.assertRaises(tls.RecoveryError) as error:
                    client.get_fids(["/cartoon"])
                self.assertNotIn("private", str(error.exception))
                request.assert_called_once()
                sleep.assert_not_called()

    def test_cloud_reads_enforce_deadline_and_reject_other_endpoints(self):
        client = tls.Quark("token=private")
        client.deadline = 10
        with patch.object(tls.requests, "request", return_value=self.response(504, code=1)) as request, \
                patch.object(tls.time, "sleep") as sleep, patch.object(tls.time, "monotonic", return_value=9.75):
            with self.assertRaises(tls.RecoveryError):
                client._send_request("POST", client.BASE_URL + "/1/clouddrive/file")
            request.assert_not_called()
            with self.assertRaisesRegex(tls.RecoveryError, "夸克下载信息读取失败"):
                client.download(["source"])
            request.assert_called_once()
            self.assertEqual(request.call_args.kwargs["timeout"], (0.25, 0.25))
            sleep.assert_not_called()

    def test_rpc_and_cloud_requests_verify_certificates_and_reject_redirects(self):
        deadline = tls.time.monotonic() + 60
        with patch.object(tls.requests, "post") as post:
            post.return_value.status_code = 307
            with self.assertRaises(tls.RecoveryError):
                tls.Aria2(deadline=deadline, host_port="https://rpc.test", secret="private", dir="/downloads")
            self.assertTrue(post.call_args.kwargs["verify"])
            self.assertFalse(post.call_args.kwargs["allow_redirects"])
            self.assertEqual(post.call_count, 1)
        with patch.object(tls.requests, "request") as request:
            request.return_value.status_code = 302
            client = tls.Quark("token=private")
            client.deadline = deadline
            with self.assertRaises(tls.RecoveryError):
                client.download(["source"])
            self.assertTrue(request.call_args.kwargs["verify"])
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertEqual(request.call_count, 1)

    def test_cloud_api_error_never_prints_server_message(self):
        with patch.object(tls.requests, "request") as request, patch("sys.stdout", new_callable=io.StringIO) as output:
            request.return_value.status_code = 200
            request.return_value.json.return_value = {"code": 1, "message": "private"}
            client = tls.Quark("token=private")
            client.deadline = tls.time.monotonic() + 60
            with self.assertRaises(tls.RecoveryError) as error:
                client.get_fids(["/cartoon"])
            self.assertNotIn("private", output.getvalue() + str(error.exception))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "cartoon"
        self.folder.mkdir()
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=str(self.root)))
        self.stdout = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.stderr = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.path = self.folder / "示例.S01E04.mkv"
        self.content = b"example video"
        self.gid = "0123456789abcdef"
        self.key = "/downloads/cartoon/示例.s01e04"
        self.record = {"gid": self.gid, "name": self.path.name, "size": len(self.content)}
        self.task = {"savepath": "/cartoon", "aria2_video_sizes": {self.key: self.record}}
        self.config = {
            "tasklist": [self.task], "cookie": ["first=private", "second=private"],
            "plugins": {"aria2": {"dir": "/downloads", "host_port": "fake", "secret": "private"}},
        }
        self.status = {
            "gid": self.gid, "status": "error", "errorCode": "1",
            "errorMessage": "SSL/TLS handshake failure: SSL I/O error",
            "completedLength": "0", "totalLength": "0",
            "files": [{"path": "/downloads/cartoon/" + self.path.name, "completedLength": "0"}],
        }
        self.status_reply = {"result": self.status}
        self.queue = {"aria2.tellActive": [], "aria2.tellWaiting": [], "aria2.tellStopped": [self.status]}
        self.rpc = self.enterContext(patch.object(tls.Aria2, "_make_rpc_request", side_effect=self.reply))
        self.client = self.enterContext(patch.object(tls, "Quark"))
        self.account = self.client.return_value
        self.account.USER_AGENT = "qas-test"
        self.account.get_fids.return_value = [{"file_path": "/cartoon", "fid": "folder"}]
        self.saved = {"file_name": self.path.name, "fid": "source", "size": len(self.content)}
        self.account.ls_dir.return_value = {"code": 0, "data": {"list": [self.saved]}}
        self.direct = dict(self.saved, download_url="https://cdn.drive.quark.cn/video?private",
                           md5=hashlib.md5(self.content, usedforsecurity=False).hexdigest())
        self.account.download.return_value = ({"code": 0, "data": [self.direct]}, "new=private")
        self.get = self.enterContext(patch.object(tls.requests, "get"))
        self.enterContext(patch.object(tls.requests.Session, "get", self.get))
        self.sleep = self.enterContext(patch.object(tls.time, "sleep"))
        self.response = self.get.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.headers = {"Content-Length": str(len(self.content))}
        self.response.iter_content.return_value = [self.content[:4], self.content[4:]]

    def reply(self, method, params=None):
        if method == "aria2.getVersion":
            return {"result": {"version": "1.36.0"}}
        if method == "aria2.tellStatus":
            self.assertEqual(params[0], self.gid)
            return self.status_reply
        rows = self.queue[method]
        return {"result": rows if method == "aria2.tellActive" else rows[params[0]:params[0] + params[1]]}

    def run_cli(self, *args):
        with patch.object(Path, "read_text", return_value=json.dumps(self.config)) as read:
            result = tls.main(["--gid-suffix", self.gid[-5:], *args])
        read.assert_called_once_with(encoding="utf-8-sig")
        self.assertNotIn("private", self.stdout.getvalue() + self.stderr.getvalue())
        return result

    def test_default_is_read_only(self):
        self.assertEqual(self.run_cli(), 0)
        self.assertIn("只读", self.stdout.getvalue())
        self.client.assert_called_once_with("first=private")
        self.account.get_fids.assert_called_once_with(["/cartoon"])
        self.account.ls_dir.assert_called_once_with("folder")
        self.account.download.assert_called_once_with(["source"])
        self.get.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])
        with self.assertRaises(SystemExit):
            tls.main(["--gid-suffix", self.gid, "--down"])

    def test_validate_record_and_ambiguity(self):
        for suffix in ("123", "abcdef", "----f", self.gid[1:], "fffff"):
            with self.subTest(suffix=suffix), self.assertRaises(tls.RecoveryError):
                tls.select_target(self.config, suffix)
        self.assertEqual(tls.select_target(self.config, self.gid.upper()).gid, self.gid)
        self.config["tasklist"].append(self.task)
        with self.assertRaises(tls.RecoveryError):
            tls.select_target(self.config, self.gid)
        self.config["tasklist"].pop()
        for invalid in ({"size": 0}, {"size": True}, {"name": "../x.mkv"}, {"confirmed": True}):
            with patch.dict(self.record, invalid), self.assertRaises(tls.RecoveryError):
                tls.select_target(self.config, self.gid)
        for path in ("/other", "../cartoon", "/x/../cartoon"):
            with patch.dict(self.task, savepath=path), self.assertRaises(tls.RecoveryError):
                tls.select_target(self.config, self.gid)

    def test_only_exact_tls_error_with_no_progress(self):
        for mismatch in ({"errorCode": "2"}, {"status": "removed"}, {"status": "paused"}, {"status": "active"},
                         {"status": "waiting"}, {"status": "complete"}, {"gid": "0000000000000000"},
                         {"errorMessage": self.status["errorMessage"] + " certificate invalid"},
                         {"completedLength": "1"}, {"files": self.status["files"] * 2},
                         {"files": [{"path": "/other"}]},
                         {"files": [dict(self.status["files"][0], completedLength="1")]}):
            with self.subTest(mismatch=mismatch), patch.dict(self.status, mismatch):
                with self.assertRaises(tls.RecoveryError):
                    tls.recover(self.config, self.gid, True)
        self.client.assert_not_called()

    def test_managed_zero_byte_hostname_failure_binds_exact_partial_path(self):
        self.use_fid_record()
        self.task["aria2_tls_failures"][self.key]["partial"] = True
        self.status["errorMessage"] = "SSL/TLS handshake failure: hostname does not match"
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        self.status["files"][0]["path"] += ".qas.part"
        tls.recover(self.config, self.gid, True)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertTrue(self.get.call_args.kwargs["verify"])
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_conflicts_including_later_pages(self):
        for method, status in (("aria2.tellWaiting", "paused"), ("aria2.tellActive", "active"),
                               ("aria2.tellStopped", "removed"), ("aria2.tellStopped", "complete")):
            other = [{"files": [{"path": "/other"}]}] * 100 + [dict(self.status, status=status)]
            with patch.dict(self.queue, {method: other}), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        self.client.assert_not_called()

    def test_rejects_same_episode_across_containers_and_normalized_numbers(self):
        for method, status in (("aria2.tellWaiting", "paused"), ("aria2.tellActive", "active"),
                               ("aria2.tellStopped", "removed"), ("aria2.tellStopped", "error")):
            files = [{"path": "/downloads/cartoon/示例.S01E4.MP4"}]
            other = dict(self.status, gid="7777777777777777", files=files, status=status)
            with patch.dict(self.queue, {method: [other]}), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        self.client.assert_not_called()
        self.queue["aria2.tellActive"] = [{"files": [{"path": "/downloads/other/示例.S01E04.mp4"},
                                                     {"path": "/downloads/cartoon/示例.S01E04.ass"}]}]
        self.assertEqual(tls.recover(self.config, self.gid, False).fid, self.saved["fid"])

    def use_fid_record(self):
        self.task["aria2_tls_failures"] = self.task.pop("aria2_video_sizes")
        self.record["fid"] = self.saved["fid"]
        self.direct["pdir_fid"] = "folder"

    def prepare_direct(self):
        self.use_fid_record()
        self.enterContext(patch.dict(os.environ, QAS_HTTPS_DIRECT_HOSTS="cdn.drive.quark.cn"))
        self.record.update(origin="direct", host="cdn.drive.quark.cn", partial=True, md5=self.direct["md5"])
        self.queue["aria2.tellStopped"] = []

    def test_direct_worker_checks_queues_twice_without_querying_a_local_id_as_gid(self):
        self.prepare_direct()
        publish = Mock()
        remember = Mock()
        result = tls.recover(self.config, self.gid, True, before_publish=publish, remember=remember)
        self.assertTrue(result.managed)
        self.assertFalse(result.from_tls_failure)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(remember.call_args.args[0]["md5"], self.direct["md5"])
        publish.assert_called_once()
        methods = [c.args[0] for c in self.rpc.call_args_list]
        self.assertEqual(methods, ["aria2.getVersion"] +
                         ["aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"] * 2)

    def test_direct_queue_never_uses_unverified_requests_or_cli(self):
        self.prepare_direct()
        self.assertEqual(self.run_cli("--download"), 1)
        for changes in (dict(origin="bad"), dict(partial=False), dict(host="example.invalid"),
                        dict(host="other.drive.quark.cn"), dict(md5="invalid"), dict(md5="0" * 32)):
            with self.subTest(changes=changes), patch.dict(self.record, changes), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=lambda: None)
        self.get.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_direct_worker_respects_aria_cancellation_and_other_matching_tasks(self):
        self.prepare_direct()
        for method, state in (("aria2.tellStopped", "removed"), ("aria2.tellWaiting", "paused"),
                              ("aria2.tellActive", "active"), ("aria2.tellStopped", "complete"),
                              ("aria2.tellStopped", "error")):
            record = dict(self.status, status=state, gid="f" * 16)
            record["files"] = [dict(self.status["files"][0], path=self.status["files"][0]["path"] + ".qas.part")]
            with patch.dict(self.queue, {method: [record]}), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=lambda: None)
        self.client.assert_not_called()
        self.get.assert_not_called()

    def test_direct_worker_rechecks_conflicts_before_publishing(self):
        self.prepare_direct()
        def content():
            self.queue["aria2.tellActive"] = [dict(self.status, status="active", gid="a" * 16)]
            yield self.content
        self.response.iter_content.return_value = content()
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True, before_publish=lambda: None)
        self.get.assert_called_once()
        self.assertEqual(list(self.folder.iterdir()), [])

    def clear_stopped(self):
        self.queue["aria2.tellStopped"] = []
        self.status_reply = {"error": {"code": 1, "message": f"GID {self.gid} is not found"}}

    def prepare_checkpoint(self, data):
        self.use_fid_record()
        prefix = self.folder / (".qas-tls-" + "3" * 32 + ".part")
        prefix.write_bytes(data)
        return prefix, dict(part=prefix.name, gid=self.gid, fid=self.saved["fid"],
                            size=len(self.content), md5=self.direct["md5"])

    def test_auto_recovery_resumes_only_its_bound_prefix(self):
        prefix, binding = self.prepare_checkpoint(self.content[:5])
        self.response.status_code = 206
        self.response.headers = {"Content-Range": "bytes 5-12/13", "Content-Length": "8"}
        self.response.iter_content.return_value = [self.content[5:]]
        tls.recover(self.config, self.gid, True, before_publish=lambda: None, checkpoint=binding)
        self.assertEqual(self.get.call_args.kwargs["headers"]["Range"], "bytes=5-")
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertFalse(prefix.exists())

    def test_delayed_retry_retains_longest_prefix_and_rechecks_all_bytes(self):
        self.use_fid_record()
        bindings = []
        self.get.side_effect = [self.video_response(0, 3), tls.requests.Timeout(), tls.requests.Timeout()]
        with self.assertRaises(tls.TransportError) as err:
            tls.recover(self.config, self.gid, True, before_publish=lambda: None, remember=bindings.append)
        self.assertTrue(err.exception.retained)
        first = self.folder / bindings[0]["part"]
        self.assertEqual(first.read_bytes(), self.content[:3])
        self.get.side_effect = [self.video_response(3, 6), tls.requests.Timeout(), tls.requests.Timeout()]
        with self.assertRaises(tls.TransportError):
            tls.recover(self.config, self.gid, True, before_publish=lambda: None, remember=bindings.append,
                        checkpoint=bindings[-1])
        second = self.folder / bindings[-1]["part"]
        self.assertNotEqual(first, second)
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), self.content[:6])
        self.get.side_effect = [self.video_response(6, len(self.content))]
        tls.recover(self.config, self.gid, True, before_publish=lambda: None, remember=bindings.append,
                    checkpoint=bindings[-1])
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertFalse(second.exists())

    def test_network_failure_on_final_check_resumes_without_transferring_again(self):
        self.use_fid_record()
        bindings = []
        self.account.download.side_effect = [self.account.download.return_value, tls.requests.Timeout("private")]
        with self.assertRaises(tls.TransportError):
            tls.recover(self.config, self.gid, True, before_publish=lambda: None, remember=bindings.append)
        self.assertFalse(self.path.exists())
        self.assertEqual((self.folder / bindings[0]["part"]).read_bytes(), self.content)
        self.account.download.side_effect = None
        tls.recover(self.config, self.gid, True, before_publish=lambda: None, checkpoint=bindings[0])
        self.get.assert_called_once()
        self.assertEqual(self.path.read_bytes(), self.content)

    def test_only_exact_smaller_completed_history_can_be_ignored_by_worker(self):
        self.use_fid_record()
        previous = {"gid": "a" * 16, "name": self.path.stem + ".mp4", "size": 12}
        self.record.update(partial=True, previous=previous)
        self.task["aria2_video_sizes"] = {self.key: dict(previous, confirmed=True)}
        self.status["files"][0]["path"] += ".qas.part"
        old = {"gid": previous["gid"], "status": "complete", "completedLength": "12",
               "files": [{"path": "/downloads/cartoon/" + previous["name"], "completedLength": "12"}]}
        self.queue["aria2.tellStopped"].append(old)
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        for change in ({"status": "removed"}, {"completedLength": "11"}, {"gid": "b" * 16}):
            with patch.dict(old, change), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=lambda: None)
        self.client.assert_not_called()
        tls.recover(self.config, self.gid, True, before_publish=lambda: None)
        self.assertEqual(self.path.read_bytes(), self.content)

    def test_checkpoint_on_disk_already_complete_is_checked_without_redownloading(self):
        prefix, binding = self.prepare_checkpoint(self.content)
        tls.recover(self.config, self.gid, True, before_publish=lambda: None, checkpoint=binding)
        self.get.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertFalse(prefix.exists())

    def test_checkpoint_rejects_wrong_file_or_corrupt_prefix_and_preserves_original(self):
        prefix, binding = self.prepare_checkpoint(b"X" * len(self.content))
        for changes in ({"part": "../" + prefix.name}, {"fid": "other"}, {"gid": "a" * 16},
                        {"size": 1}, {"md5": "0" * 32}):
            with self.subTest(changes=changes), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=lambda: None,
                            checkpoint=dict(binding, **changes))
            self.assertEqual(list(self.folder.iterdir()), [prefix])
            self.assertEqual(prefix.read_bytes(), b"X" * len(self.content))
        self.get.assert_not_called()
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True, before_publish=lambda: None, checkpoint=binding)
        self.assertEqual(list(self.folder.iterdir()), [prefix])
        self.assertEqual(prefix.read_bytes(), b"X" * len(self.content))
        for request in self.get.call_args_list:
            self.assertEqual(request.kwargs["headers"]["Range"], "bytes=0-0")

    def test_auto_recovery_with_receipt_rechecks_all_queues_after_history_cleared(self):
        self.use_fid_record()
        self.clear_stopped()
        self.assertEqual(self.run_cli("--download"), 1)
        self.client.assert_not_called()
        self.rpc.reset_mock()
        publish = Mock()
        tls.recover(self.config, self.gid, True, before_publish=publish)
        self.assertEqual(self.path.read_bytes(), self.content)
        publish.assert_called_once_with()
        self.assertEqual(self.account.download.call_args_list, [call(["source"])] * 2)
        checks = ["aria2.tellStatus", "aria2.tellStopped", "aria2.tellWaiting", "aria2.tellActive"]
        self.assertEqual([c.args[0] for c in self.rpc.call_args_list], ["aria2.getVersion"] + checks * 2)
        output = self.stderr.getvalue() + self.stdout.getvalue()
        self.assertIn("已保存的零进度 TLS", output)
        self.assertNotIn(self.gid, output)
        self.assertNotIn("is not found", output)

    def test_missing_gid_requires_exact_rpc_error_and_valid_original_receipt(self):
        self.use_fid_record()
        self.clear_stopped()
        for invalid in ({"fid": ""}, {"fid": "  "}, {"fid": None}, {"fid": True}, {"fid": "0"}, {"cancelled": True}):
            with patch.dict(self.record, invalid), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=Mock())
        error = self.status_reply["error"]
        for invalid in (None, {}, {"error": {}}, {"result": None}, {"result": {}, "error": error},
                        {"error": dict(error, code=2)}, {"error": dict(error, code=True)},
                        {"error": dict(error, message="GID 7777777777777777 is not found")},
                        {"error": dict(error, message=error["message"] + " private")},
                        {"error": {"code": 1, "message": "private"}},
                        {"result": dict(self.status, status="removed")},
                        {"result": dict(self.status, completedLength="1")},
                        {"result": dict(self.status, errorMessage="certificate invalid")}):
            self.status_reply = invalid
            with self.subTest(invalid=invalid), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=Mock())
        self.client.assert_not_called()
        self.assertNotIn("private", self.stderr.getvalue() + self.stdout.getvalue())

    def test_legacy_record_never_authorizes_missing_gid_even_with_fid(self):
        self.clear_stopped()
        for legacy in ({}, {"fid": self.saved["fid"]}):
            with patch.dict(self.record, legacy), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=Mock())
        self.client.assert_not_called()
        self.status_reply = {"result": self.status}
        self.queue["aria2.tellStopped"] = [self.status]

        def clear_during_transfer(_):
            self.clear_stopped()
            return [self.content]

        self.response.iter_content.side_effect = clear_during_transfer
        publish = Mock()
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True, before_publish=publish)
        self.get.assert_called_once()
        publish.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_missing_gid_still_checks_queue_conflicts_and_cancellation_before_publish(self):
        self.use_fid_record()
        self.clear_stopped()
        publish = Mock()
        for method, status in (("aria2.tellWaiting", "paused"), ("aria2.tellActive", "active"),
                               ("aria2.tellStopped", "removed"), ("aria2.tellStopped", "complete")):
            other = dict(self.status, gid="7777777777777777", status=status,
                         files=[{"path": "/downloads/cartoon/示例.S01E4.MP4"}])
            with patch.dict(self.queue, {method: [other]}), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=publish)
        self.client.assert_not_called()

        def cancel_during_transfer(_):
            self.queue["aria2.tellStopped"].append(dict(self.status, status="removed", files=[]))
            return [self.content]

        self.response.iter_content.side_effect = cancel_during_transfer
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True, before_publish=publish)
        publish.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_new_record_verifies_parent_and_hash_twice_without_directory_scan(self):
        self.use_fid_record()
        validated = []

        def before_publish():
            self.assertFalse(self.path.exists())
            self.assertEqual(self.account.download.call_count, 2)
            validated.append(True)

        with patch.object(tls, "file_crc64") as crc:
            result = tls.recover(self.config, self.gid, True, before_publish=before_publish)
            crc.assert_not_called()
        self.get.assert_called_once()
        self.assertEqual(result, tls.select_target(self.config, self.gid))
        self.assertEqual(validated, [True])
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(self.account.get_fids.call_args_list, [call(["/cartoon"])] * 2)
        self.assertEqual(self.account.download.call_args_list, [call(["source"])] * 2)
        self.account.ls_dir.assert_not_called()

    def prepare_crc_fallback(self):
        self.use_fid_record()
        self.direct["md5"] = "f" * 32
        self.fresh = dict(self.direct, download_url="https://fresh.pds.quark.cn/file?private")
        self.crc = 12345678901234567890
        self.etag = '"' + "ab" * 16 + '-123"'

    def crc_probes(self):
        refreshed = ({"code": 0, "data": [self.fresh]}, "fresh=private")
        self.account.download.side_effect = [self.account.download.return_value, refreshed, refreshed]
        probes = []
        for offset in (0, len(self.content) - 1):
            probe = Mock(status_code=206, headers={
                "Content-Length": "1", "Content-Range": f"bytes {offset}-{offset}/{len(self.content)}",
                "ETag": self.etag, "x-oss-object-type": "Multipart", "x-oss-hash-crc64ecma": str(self.crc)})
            probe.iter_content.return_value = iter([self.content[offset:offset + 1]])
            probes.append(probe)
        self.get.reset_mock()
        self.get.side_effect = [self.get.return_value, *map(nullcontext, probes)]
        return probes

    def test_md5_mismatch_requires_fresh_link_matching_probes_and_whole_file_crc(self):
        self.prepare_crc_fallback()
        probes = self.crc_probes()
        checked = []

        def whole_file(output, deadline):
            output.seek(0)
            checked.append(output.read())
            return self.crc

        with patch.object(tls, "file_crc64", side_effect=whole_file) as crc:
            self.assertEqual(self.run_cli("--download"), 0)
        crc.assert_called_once()
        self.assertEqual(checked, [self.content])
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.account.download.call_args_list[:2], [call(["source"])] * 2)
        for index, offset in enumerate((0, len(self.content) - 1)):
            request = self.get.call_args_list[index + 1]
            self.assertEqual(request.args[0], self.fresh["download_url"])
            self.assertEqual(request.kwargs["headers"]["Cookie"], "fresh=private")
            self.assertEqual(request.kwargs["headers"]["Range"], f"bytes={offset}-{offset}")
            self.assertEqual(request.kwargs["headers"]["Accept-Encoding"], "identity")
            self.assertTrue(request.kwargs["verify"])
            self.assertFalse(request.kwargs["allow_redirects"])
            self.assertTrue(request.kwargs["stream"])
            probes[index].iter_content.assert_called_once_with(1)
        logs = self.stdout.getvalue() + self.stderr.getvalue()
        for value in (self.etag, str(self.crc), self.direct["md5"], "https://"):
            self.assertNotIn(value, logs)

    def test_crc_fallback_rejects_changed_identity_or_untrusted_fresh_link_before_probing(self):
        self.prepare_crc_fallback()
        for changes in ({"fid": "other"}, {"file_name": "other.mkv"}, {"size": 14}, {"pdir_fid": "moved"},
                        {"md5": "b" * 32}, {"download_url": "https://untrusted.invalid/?private"}):
            with self.subTest(changes=changes), patch.dict(self.fresh, changes), patch.object(tls, "file_crc64") as crc:
                self.crc_probes()
                self.account.download.reset_mock()
                self.assertEqual(self.run_cli("--download"), 1)
                self.assertEqual(self.account.download.call_count, 2)
                self.get.assert_called_once()
                crc.assert_not_called()
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_crc_fallback_rejects_missing_invalid_or_inconsistent_headers(self):
        self.prepare_crc_fallback()
        for index, header, value in (
                (0, "Content-Range", None), (1, "Content-Range", "bytes 0-0/13"),
                (0, "Content-Range", "bytes 0-0/14"), (1, "Content-Length", None),
                (0, "Content-Length", "2"), (1, "Content-Encoding", "gzip"),
                (0, "x-oss-object-type", None), (1, "x-oss-object-type", "Normal"),
                (0, "ETag", None), (1, "ETag", '"' + "c" * 32 + '-123"'),
                (0, "x-oss-hash-crc64ecma", None), (1, "x-oss-hash-crc64ecma", "42")):
            with self.subTest(index=index, header=header, value=value), patch.object(tls, "file_crc64", return_value=self.crc):
                probe = self.crc_probes()[index]
                if value is None:
                    del probe.headers[header]
                else:
                    probe.headers[header] = value
                self.assertEqual(self.run_cli("--download"), 1)
                self.assertEqual(list(self.folder.iterdir()), [])
        for key, value in (("ETag", self.etag.strip('"')), ("ETag", '"' + "ab" * 16 + '"'),
                           ("ETag", '"private-123"'), ("x-oss-hash-crc64ecma", "+" + str(self.crc))):
            with self.subTest(key=key, value=value), patch.object(tls, "file_crc64", return_value=self.crc):
                for probe in self.crc_probes():
                    probe.headers[key] = value
                self.assertEqual(self.run_cli("--download"), 1)
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_crc_fallback_rejects_wrong_status_bytes_or_file_crc(self):
        self.prepare_crc_fallback()
        for index, status, chunks in ((0, 200, [self.content[:1]]), (0, 206, []), (0, 206, [b"x"]),
                                      (1, 206, [b"x"]), (1, 206, [self.content[-1:], b"x"])):
            with self.subTest(index=index, status=status, chunks=chunks), patch.object(tls, "file_crc64", return_value=self.crc):
                probe = self.crc_probes()[index]
                probe.status_code = status
                probe.iter_content.return_value = iter(chunks)
                self.assertEqual(self.run_cli("--download"), 1)
                self.assertEqual(list(self.folder.iterdir()), [])
        self.crc_probes()
        with patch.object(tls, "file_crc64", return_value=self.crc + 1) as crc:
            self.assertEqual(self.run_cli("--download"), 1)
            crc.assert_called_once()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_crc_probe_network_error_is_redacted_and_never_publishes(self):
        self.prepare_crc_fallback()
        self.crc_probes()[1].iter_content.side_effect = tls.requests.Timeout("private URL and Cookie")
        with patch.object(tls, "file_crc64", return_value=self.crc):
            self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_download_response_parent_or_hash_cannot_change(self):
        self.use_fid_record()
        with patch.dict(self.direct, pdir_fid="wrong"), self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        self.get.assert_not_called()
        callback = Mock()
        for changed in ({"pdir_fid": "wrong"}, {"md5": "1" * 32}, {"fid": "other"}):
            second = dict(self.direct, **changed)
            self.account.download.side_effect = [self.account.download.return_value, ({"code": 0, "data": [second]}, "")]
            with self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True, before_publish=callback)
            self.assertEqual(list(self.folder.iterdir()), [])
        self.account.ls_dir.assert_not_called()
        callback.assert_not_called()

    def test_recover_new_record_with_equivalent_failed_attempts(self):
        self.task["aria2_tls_failures"] = self.task.pop("aria2_video_sizes")
        for fid in (None, "other"):
            self.record["fid"] = fid
            with self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        self.record["fid"] = self.saved["fid"]
        self.queue["aria2.tellStopped"].extend([dict(self.status, gid=f"{i:016x}") for i in (1, 2)])
        self.assertEqual(self.run_cli("--download"), 0)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertIn("AriaNg", self.stdout.getvalue())
        self.assertIn("100%", self.stderr.getvalue())
        self.assertEqual(self.account.ls_dir.call_args_list[-2:], [call("folder")] * 2)
        self.get.assert_called_once_with(self.direct["download_url"], headers={
            "User-Agent": "qas-test", "Cookie": "new=private", "Accept-Encoding": "identity"},
            verify=True, allow_redirects=False, stream=True, timeout=(10, 30))
        self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(self.get.call_count, 1)

    def test_reject_cloud_metadata_mismatch_and_untrusted_urls(self):
        for item, diff in ((self.saved, {"file_name": "other.mkv"}), (self.saved, {"size": 1}),
                           (self.direct, {"fid": "wrong"}), (self.direct, {"file_name": "other.mkv"}),
                           (self.direct, {"size": 1}), (self.direct, {"md5": "missing"})):
            with patch.dict(item, diff), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        for url in ("http://cdn.drive.quark.cn/a", "https://cdn.drive.quark.cn.evil.test/",
                    "https://cdn.drive.quark.cn@evil.test/", "https://x@cdn.drive.quark.cn/",
                    "https://cdn.drive.quark.cn:8080/", "https://evil.test\\@cdn.drive.quark.cn/"):
            with patch.dict(self.direct, download_url=url), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        self.get.assert_not_called()

    def test_existing_files_and_sidecars(self):
        with patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=""), self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        for path in (self.path, self.path.with_suffix(".mp4"), self.path.with_suffix(".mkv.aria2")):
            path.write_bytes(b"untouched")
            with self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
            self.assertEqual(path.read_bytes(), b"untouched")
            path.unlink()
        with patch.object(Path, "is_symlink", return_value=True), self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        self.get.assert_not_called()

    def test_bad_http_or_bytes_cleans_only_temporary_file(self):
        unrelated = self.folder / ".qas-tls-unrelated.part"
        unrelated.write_bytes(b"existing")
        for status, data in ((302, self.content), (206, self.content), (200, self.content[:-1]),
                             (200, self.content + b"x"), (200, self.content[::-1])):
            self.response.status_code = status
            self.response.iter_content.return_value = [data]
            with self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
            self.assertEqual(list(self.folder.iterdir()), [unrelated])
            self.assertEqual(unrelated.read_bytes(), b"existing")

    def test_retries_once_with_fresh_checked_url_and_redacts_errors(self):
        self.get.side_effect = tls.requests.Timeout("https://private.test/?token=private")
        self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(self.account.download.call_count, 2)
        self.assertEqual(self.get.call_count, 2)
        self.sleep.assert_not_called()
        self.assertIn("Timeout", self.stderr.getvalue())
        self.assertEqual(list(self.folder.iterdir()), [])

    def video_response(self, start, stop):
        size = len(self.content)
        headers = {"Content-Length": str(size - start)}
        if start:
            headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"

        def chunks():
            yield self.content[start:stop]
            if stop < size:
                raise tls.requests.exceptions.ChunkedEncodingError("private")

        response = Mock(status_code=206 if start else 200, headers=headers)
        response.iter_content.return_value = chunks()
        return nullcontext(response)

    def test_progress_allows_repeated_interruptions_and_resets_stall_count(self):
        self.get.side_effect = [
            self.video_response(0, 3), self.video_response(3, 6), tls.requests.Timeout("private"),
            self.video_response(6, 9), tls.requests.ConnectionError("private"), self.video_response(9, 13),
        ]
        self.assertEqual(self.run_cli("--download"), 0)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(self.account.download.call_count, 7)  # 首次、五次重试、发布前核验
        self.assertEqual(self.sleep.call_args_list, [call(0.5), call(1), call(2), call(4), call(8)])
        ranges = [request.kwargs["headers"].get("Range") for request in self.get.call_args_list]
        self.assertEqual(ranges, [None, "bytes=3-", "bytes=6-", "bytes=6-", "bytes=9-", "bytes=9-"])
        for request in self.get.call_args_list:
            self.assertTrue(request.kwargs["verify"])
            self.assertFalse(request.kwargs["allow_redirects"])

    def test_two_consecutive_stalls_stop_even_when_server_restarts_download(self):
        self.get.side_effect = [self.video_response(0, 5), self.video_response(0, 2), self.video_response(0, 4)]
        self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.account.download.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_tiny_progress_still_stops_after_five_retries(self):
        self.get.side_effect = [self.video_response(i, i + 1) for i in range(6)]
        self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(self.get.call_count, 6)
        self.assertEqual(self.account.download.call_count, 6)
        self.assertEqual(self.sleep.call_count, 5)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_sustained_progress_survives_more_than_five_network_interruptions(self):
        self.get.side_effect = [self.video_response(i, i + 2) for i in range(0, 13, 2)]
        with patch.object(tls, "RETRY_PROGRESS", 2):
            self.assertEqual(self.run_cli("--download"), 0)
        self.assertEqual(self.get.call_count, 7)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertLessEqual(max(c.args[0] for c in self.sleep.call_args_list), 8)

    def test_retry_backoff_cannot_exceed_transfer_deadline(self):
        self.get.side_effect = [self.video_response(0, 5)]
        with patch.object(tls.time, "monotonic", return_value=100), self.assertRaisesRegex(tls.RecoveryError, "时限"):
            tls.recover(self.config, self.gid, True, deadline=100.25)
        self.sleep.assert_not_called()
        self.get.assert_called_once()
        self.account.download.assert_called_once()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_retry_resets_partial_progress(self):
        def partial():
            yield self.content[:5]
            raise tls.requests.Timeout("private")

        updated = dict(self.direct, download_url="https://cdn.pds.quark.cn/file")
        self.account.download.side_effect = [self.account.download.return_value, ({"code": 0, "data": [updated]}, ""),
                                             self.account.download.return_value]
        self.account.cookie = "first=private"
        self.response.iter_content.side_effect = [partial(), [self.content]]
        self.assertEqual(self.run_cli("--download"), 0)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(self.get.call_args.args[0], updated["download_url"])
        self.assertEqual(self.get.call_args.kwargs["headers"]["Range"], "bytes=5-")
        self.assertIn("从头下载", self.stderr.getvalue())

    def test_retry_resumes_only_a_verified_range_and_hashes_the_whole_file(self):
        def partial():
            yield self.content[:5]
            raise tls.requests.ConnectionError("private")

        for start, rest in ((4, self.content[5:]), (5, b"x" * 8), (5, self.content[5:])):
            first = Mock()
            first.__enter__ = Mock(return_value=self.response)
            first.__exit__ = Mock(return_value=False)
            self.response.iter_content.return_value = partial()
            second = Mock()
            second.__enter__ = Mock(return_value=second)
            second.__exit__ = Mock(return_value=False)
            second.status_code = 206
            second.headers = {"Content-Range": f"bytes {start}-12/13", "Content-Length": "8"}
            second.iter_content.return_value = [rest]
            self.get.reset_mock()
            self.get.side_effect = [first, second, nullcontext(Mock(status_code=200, headers={}))]
            with self.subTest(start=start, rest=rest):
                if start != 5 or rest != self.content[5:]:
                    with self.assertRaises(tls.RecoveryError):
                        tls.recover(self.config, self.gid, True)
                    self.assertEqual(list(self.folder.iterdir()), [])
                else:
                    tls.recover(self.config, self.gid, True)
                    self.assertEqual(self.path.read_bytes(), self.content)
                    self.assertIn("保留 5 字节", self.stderr.getvalue())
                ranges = [request.kwargs["headers"].get("Range") for request in self.get.call_args_list]
                probe = ["bytes=0-0"] if start == 5 and rest != self.content[5:] else []
                self.assertEqual(ranges, [None, "bytes=5-", *probe])

    def test_changed_hash_on_retry_does_not_publish(self):
        self.use_fid_record()
        self.get.side_effect = tls.requests.Timeout("private")
        other = dict(self.direct, md5="a" * 32)
        self.account.download.side_effect = [self.account.download.return_value, ({"code": 0, "data": [other]}, "")]
        with self.assertRaises(tls.RecoveryError):
            tls.recover(self.config, self.gid, True)
        self.assertEqual(self.get.call_count, 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_before_publish_abort_and_dry_run(self):
        callback = Mock(side_effect=tls.RecoveryError("任务已取消"))
        target = tls.recover(self.config, self.gid, False, before_publish=callback)
        self.assertEqual(target.fid, "source")
        callback.assert_not_called()
        with self.assertRaisesRegex(tls.RecoveryError, "任务已取消"):
            tls.recover(self.config, self.gid, True, before_publish=callback)
        callback.assert_called_once_with()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_deadline_before_start_mid_transfer_and_before_publish(self):
        with patch.object(tls.time, "monotonic", return_value=100) as clock:
            with self.assertRaisesRegex(tls.RecoveryError, "时限"):
                tls.recover(self.config, self.gid, True, deadline=100)
            self.rpc.assert_not_called()

            def slow():
                yield self.content[:5]
                clock.return_value = 102
                yield self.content[5:]

            self.response.iter_content.return_value = slow()
            with self.assertRaisesRegex(tls.RecoveryError, "时限"):
                tls.recover(self.config, self.gid, True, deadline=101)
            self.assertEqual(self.get.call_args.kwargs["timeout"], (1, 1))
            self.assertEqual(list(self.folder.iterdir()), [])
            self.response.iter_content.return_value = [self.content]
            with self.assertRaisesRegex(tls.RecoveryError, "时限"):
                tls.recover(self.config, self.gid, True, deadline=103,
                            before_publish=lambda: setattr(clock, "return_value", 103))
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_progress_on_time_and_percentage(self):
        with patch.object(tls.time, "monotonic", return_value=100) as clock:
            def slow():
                clock.return_value = 121
                yield self.content[:1]
                yield self.content[1:2]
                yield self.content[2:]

            self.response.iter_content.return_value = slow()
            tls.recover(self.config, self.gid, True, deadline=200)
        self.assertIn("已下载 7.69%", self.stderr.getvalue())
        self.assertIn("已下载 15.38%", self.stderr.getvalue())

    def test_sub_percent_progress_and_slow_transfer_budget(self):
        self.assertEqual(tls.recovery_timeout(1), 7200)
        self.assertGreater(tls.recovery_timeout(3 * 1024**3), 12 * 3600)
        self.assertEqual(tls.recovery_timeout(10**12), 24 * 3600)
        target = tls.replace(tls.select_target(self.config, self.gid), size=2**30)
        self.response.headers = {}
        with patch.object(tls.time, "monotonic", return_value=100) as clock:
            def slow():
                clock.return_value = 121
                yield b"v" * 2150400
                raise tls.requests.Timeout()

            self.response.iter_content.return_value = slow()
            with self.assertRaises(tls.requests.Timeout):
                tls.stream_video(io.BytesIO(), self.account, target, (self.direct["download_url"], "", ""), 500,
                                 hashlib.md5(usedforsecurity=False))
        self.assertIn("已下载 0.20% · 2.05 MiB / 1024.00 MiB · 100.0 KiB/s", self.stderr.getvalue())

    def test_recovery_api_does_not_expose_exception_details(self):
        self.get.side_effect = tls.requests.Timeout("https://private.test/?token=private")
        with self.assertRaisesRegex(tls.RecoveryError, "Timeout") as error:
            tls.recover(self.config, self.gid, True)
        self.assertNotIn("private", str(error.exception) + self.stderr.getvalue() + self.stdout.getvalue())
        self.assertEqual(list(self.folder.iterdir()), [])
    def test_superseded_transfer_stops_during_progress(self):
        def data():
            yield self.content[:5]
            self.fail("不应继续读取已替换的旧文件")

        self.response.iter_content.return_value = data()
        check = Mock(side_effect=[None, tls.RecoveryError("停止发布旧版")])
        with self.assertRaisesRegex(tls.RecoveryError, "停止发布旧版"):
            tls.recover(self.config, self.gid, True, check_current=check)
        self.assertEqual(check.call_count, 2)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_failed_publication_keeps_verified_temporary_download(self):
        with patch.object(tls, "publish_download", side_effect=OSError(22, "private")):
            with self.assertRaisesRegex(tls.RecoveryError, "错误码 22"):
                tls.recover(self.config, self.gid, True)
        self.assertFalse(self.path.exists())
        temporary, = self.folder.glob(".qas-tls-*.part")
        self.assertEqual(temporary.read_bytes(), self.content)

    def test_atomic_no_replace_when_destination_appears(self):
        publish = tls.publish_download

        def raced(source, target, **kwargs):
            target.write_bytes(b"concurrent")
            publish(source, target, **kwargs)

        with patch.object(tls, "publish_download", side_effect=raced):
            self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), b"concurrent")

    def test_existing_temporary_path_is_never_reused_or_removed(self):
        conflict = self.folder / ".qas-tls-existing.part"
        conflict.write_bytes(b"untouched")
        with patch.object(tls.secrets, "token_hex", return_value="existing"):
            self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(conflict.read_bytes(), b"untouched")
        self.get.assert_not_called()

    def test_rechecks_aria2_after_download(self):
        def concurrent(_):
            self.queue["aria2.tellActive"].append(dict(self.status, status="active"))
            return [self.content]

        self.response.iter_content.side_effect = concurrent
        self.assertEqual(self.run_cli("--download"), 1)
        self.assertEqual(list(self.folder.iterdir()), [])
