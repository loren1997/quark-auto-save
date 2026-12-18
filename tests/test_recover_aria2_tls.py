import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import recover_aria2_tls as tls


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
        self.response = self.get.return_value.__enter__.return_value
        self.response.status_code = 200
        self.response.headers = {"Content-Length": str(len(self.content))}
        self.response.iter_content.return_value = [self.content[:4], self.content[4:]]

    def reply(self, method, params=None):
        if method == "aria2.getVersion":
            return {"result": {"version": "1.36.0"}}
        if method == "aria2.tellStatus":
            self.assertEqual(params[0], self.gid)
            return {"result": self.status}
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

    def test_conflicts_including_later_pages(self):
        for method, status in (("aria2.tellWaiting", "paused"), ("aria2.tellActive", "active"),
                               ("aria2.tellStopped", "removed"), ("aria2.tellStopped", "complete")):
            other = [{"files": [{"path": "/other"}]}] * 100 + [dict(self.status, status=status)]
            with patch.dict(self.queue, {method: other}), self.assertRaises(tls.RecoveryError):
                tls.recover(self.config, self.gid, True)
        self.client.assert_not_called()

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
        self.assertIn("75%", self.stderr.getvalue())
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
        self.assertIn("Timeout", self.stderr.getvalue())
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_retry_resets_partial_progress(self):
        def partial():
            yield self.content[:5]
            raise tls.requests.Timeout("private")

        updated = dict(self.direct, download_url="https://cdn.pds.quark.cn/file")
        self.account.download.side_effect = [self.account.download.return_value, ({"code": 0, "data": [updated]}, "")]
        self.account.cookie = "first=private"
        self.response.iter_content.side_effect = [partial(), [self.content]]
        self.assertEqual(self.run_cli("--download"), 0)
        self.assertEqual(self.path.read_bytes(), self.content)
        self.assertEqual(self.get.call_args.args[0], updated["download_url"])

    def test_atomic_no_replace_when_destination_appears(self):
        link = os.link

        def raced(source, target, **kwargs):
            target.write_bytes(b"concurrent")
            link(source, target, **kwargs)

        with patch.object(os, "link", side_effect=raced):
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
