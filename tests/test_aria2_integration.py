import contextlib
import functools
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from plugins.aria2 import Aria2


@unittest.skipUnless(shutil.which("aria2c"), "aria2c is not installed; CI installs it")
class Aria2IntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))
        sample = b"quark-auto-save real aria2 integration\n" * 128
        (root / "sample.mp4").write_bytes(sample)

        class Handler(SimpleHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/expired.mp4":
                    self.send_error(403)
                    return
                super().do_GET()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        log_path = root / "aria2.log"
        log = self.enterContext(log_path.open("wb"))
        process = subprocess.Popen([
            shutil.which("aria2c"), "--no-conf", "--enable-rpc=true", "--rpc-listen-all=false",
            f"--rpc-listen-port={port}", "--rpc-secret=integration-only", "--disable-ipv6=true",
            "--enable-dht=false", "--enable-dht6=false", "--enable-peer-exchange=false",
            "--file-allocation=none", "--max-concurrent-downloads=1", "--summary-interval=0",
            f"--dir={root / 'downloads'}",
        ], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def stop():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("aria2 RPC did not start: " + log_path.read_text(errors="replace"))
        (root / "downloads").mkdir(exist_ok=True)
        self.enterContext(patch.dict(os.environ, {"QAS_ARIA2_LOCAL_DIR": str(root / "downloads")}))
        plugin = Aria2(host_port=f"127.0.0.1:{port}", secret="integration-only", dir=str(root / "downloads"))
        self.assertTrue(plugin.is_active, output.getvalue() + log_path.read_text(errors="replace"))
        self.root, self.sample, self.server, self.plugin = root, sample, server, plugin
        self.output, self.log_path = output, log_path

    def wait_status(self, gid, ready):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = self.plugin.statuses_by_gid([gid], ["status", "errorCode", "completedLength"])[gid]["result"]
            if ready(status):
                return status
            time.sleep(0.05)
        self.fail(self.output.getvalue() + self.log_path.read_text(errors="replace"))

    def terminal_status(self, gid):
        return self.wait_status(gid, lambda row: row["status"] in ("error", "complete"))

    def test_quark_pipelining_resumes_from_control_file_after_link_refresh(self):
        self._resume_after_link_refresh(upgrade=False)

    def test_quark_upgrade_keeps_stage_and_old_video_after_link_refresh(self):
        self._resume_after_link_refresh(upgrade=True)

    def _resume_after_link_refresh(self, *, upgrade):
        os.environ.update(QAS_ARIA2_STAGE_NEW="1", QAS_HTTPS_DIRECT_HOSTS="")
        rpc = self.plugin._make_rpc_request
        # 只缩小测试进程的最小拆分阈值，插件应沿用下载器的分片配置。
        self.assertEqual(rpc("aria2.changeGlobalOption", [{"min-split-size": "1M"}])["result"], "OK")
        defaults = rpc("aria2.getGlobalOption")["result"]
        piece = int(defaults["piece-length"])
        data = b"".join(bytes([i]) * piece for i in range(1, 9)) + b"tail"
        expired = threading.Event()
        self.addCleanup(expired.set)
        resumed = []

        class RangeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/old" and expired.is_set():
                    self.send_error(403)
                    return
                requested = self.headers.get("Range")
                start, _, end = (requested or "bytes=0-").removeprefix("bytes=").partition("-")
                start = int(start)
                end = min(int(end) if end else len(data) - 1, len(data) - 1)
                self.send_response(206 if requested else 200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if self.path == "/new":
                    self.send_header("Connection", "close")
                if requested:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.end_headers()
                if self.path == "/old":
                    # 等 RPC 确认第一片写入并暂停，避免靠限速或固定延时制造断点。
                    if start == 0:
                        self.wfile.write(data[:piece])
                    expired.wait(15)
                    self.close_connection = True
                    return
                # 换链后 aria2 先用普通 GET 探测文件长度。探测只给响应头，确保首片来自断点。
                if requested:
                    resumed.append(start)
                    self.wfile.write(memoryview(data)[start:end + 1])

            def log_message(self, *args):
                pass

        self.server.RequestHandlerClass = RangeHandler
        submit = self.plugin.add_uri

        def local_submit(params):
            (url,), options = params
            return submit([[f"http://127.0.0.1:{self.server.server_port}{urlsplit(url).path}"], options])

        self.enterContext(patch.object(self.plugin, "add_uri", side_effect=local_submit))
        account = Mock(cookie="integration-only", USER_AGENT="qas-test")
        account.download.side_effect = [
            ({"code": 0, "data": [{"fid": "clip", "file_name": "clip.mp4", "size": len(data),
              "download_url": f"https://dl.drive.quark.cn/{path}"}]}, "") for path in ("old", "new")
        ]
        task = {"savepath": "/cartoon", "addition": {"aria2": {"pause": True}},
                "aria2_pending": {"clip": {"path": "/cartoon/clip.mp4", "size": len(data)}}}
        folder = self.root / "downloads" / "cartoon"
        old = folder / "clip.mkv"
        key = (folder / "clip").as_posix()
        if upgrade:
            folder.mkdir()
            old.write_bytes(self.sample)
            task["taskname"] = "clip"
        self.plugin.run(task, account=account)
        first = task["aria2_pending_upgrades"][key] if upgrade else task["aria2_tracking"]["clip"]
        gid = first["gid"]
        stage = first["stage"] if upgrade else "clip.mp4.qas.part"
        if upgrade:
            self.assertRegex(stage, r"^clip\.mp4\.qas-[0-9a-f]{32}\.part$")
            self.assertEqual(old.read_bytes(), self.sample)
        options = rpc("aria2.getOption", [gid])["result"]
        self.assertEqual(options["enable-http-pipelining"], "true")
        self.assertEqual((options["split"], options["max-connection-per-server"]), ("4", "4"))
        for option in ("piece-length", "min-split-size"):
            self.assertEqual(options[option], defaults[option])
        rpc("aria2.unpause", [gid])
        self.wait_status(gid, lambda row: int(row["completedLength"]) >= piece)
        rpc("aria2.forcePause", [gid])
        paused = self.wait_status(gid, lambda row: row["status"] == "paused")
        self.assertEqual(int(paused["completedLength"]), piece)
        expired.set()
        rpc("aria2.unpause", [gid])
        self.assertEqual(self.terminal_status(gid)["errorCode"], "22")
        control = folder / (stage + ".aria2")
        self.assertTrue(control.is_file())
        if upgrade:
            checkpoint = control.read_bytes()
            self.assertTrue(checkpoint)
            self.assertEqual(old.read_bytes(), self.sample)
            self.assertEqual((folder / stage).read_bytes()[:piece], data[:piece])

        first["submitted_at"] -= 60
        self.plugin.run(task, account=account)
        second = task["aria2_pending_upgrades"][key] if upgrade else task["aria2_tracking"]["clip"]
        retry = second["gid"]
        self.assertNotEqual(retry, gid)
        options = rpc("aria2.getOption", [retry])["result"]
        if upgrade:
            self.assertEqual(second["stage"], stage)
            self.assertEqual(control.read_bytes(), checkpoint)
            self.assertEqual(old.read_bytes(), self.sample)
            self.assertFalse((folder / "clip.mp4").exists())
        else:
            self.assertEqual(options["enable-http-pipelining"], defaults["enable-http-pipelining"])
        self.assertEqual(options["piece-length"], str(piece))
        rpc("aria2.unpause", [retry])
        self.assertEqual(self.terminal_status(retry)["status"], "complete")
        self.assertGreater(len(set(resumed)), 1, resumed)
        self.assertEqual(min(resumed), piece)
        self.assertFalse(control.exists())
        if upgrade:
            self.assertEqual(old.read_bytes(), self.sample)
            self.assertEqual((folder / stage).read_bytes(), data)
            self.assertFalse((folder / "clip.mp4").exists())
        self.plugin.run(task, account=account)
        self.assertEqual((folder / "clip.mp4").read_bytes(), data)
        self.assertNotIn("aria2_tracking", task)
        if upgrade:
            self.assertEqual(task["aria2_video_sizes"][key]["gid"], retry)
            self.assertTrue(task["aria2_video_sizes"][key]["confirmed"])
            self.assertNotIn("aria2_pending_upgrades", task)
            self.assertNotIn("aria2_pending", task)
            self.assertEqual([p.name for p in folder.iterdir()], ["clip.mp4"])
            self.assertEqual(account.download.call_count, 2)

    def test_tls_receipt_and_cleared_history_with_real_aria2(self):
        from scripts import recover_aria2_tls as tls
        client = tls.Aria2(deadline=time.monotonic() + 15, host_port=self.plugin.host_port,
                           secret=self.plugin.secret, dir="/downloads")
        target = tls.Target("aaaaaaaaaaaaaaaa", "样例.mp4", 10, "test", "/cartoon", "cartoon",
                            "/downloads/cartoon/样例.mp4", from_tls_failure=True)
        self.assertTrue(client.is_active)
        with self.assertRaises(tls.RecoveryError):
            tls.check_aria2(client, target)
        tls.check_aria2(client, target, automatic=True)
        self.assertEqual(self.plugin._make_rpc_request("aria2.getGlobalStat")["result"]["numStoppedTotal"], "0")

    def test_manual_latest_recovers_only_missing_episode_with_expired_gid(self):
        plugin, sample = self.plugin, self.sample
        folder = self.root / "downloads" / "cartoon"
        folder.mkdir()
        self.assertEqual(list(folder.iterdir()), [])
        initial_dir = plugin._make_rpc_request("aria2.getGlobalOption")["result"]["dir"]
        missing = "ffffffffffffffff"
        self.assertTrue(plugin._missing_gid(plugin.statuses_by_gid([missing], ["status"])[missing]))
        name = "示例 (2023).S01E108.mp4"
        latest = {"fid": "cloud108", "name": name, "size": len(sample)}
        key = (folder / "示例 (2023).s01e108").as_posix()
        previous_key = (folder / "示例 (2023).s01e107").as_posix()
        previous = {"gid": "aaaaaaaaaaaaaaaa", "name": "示例 (2023).S01E107.mp4", "size": len(sample)}
        task = {"taskname": "示例 (2023)", "savepath": "/cartoon",
                "addition": {"aria2": {"auto_download": True, "download_existing": False}},
                "aria2_video_sizes": {key: {"gid": missing, "name": name, "size": len(sample)},
                                      previous_key: previous.copy()}}
        account = Mock(cookie="integration-only", USER_AGENT="quark-auto-save-test")
        account.download.return_value = ({"code": 0, "data": [{
            "fid": "cloud108", "file_name": name, "size": len(sample),
            "download_url": f"http://127.0.0.1:{self.server.server_port}/sample.mp4",
        }]}, "")

        plugin.run(task, account=account, tree=False, manual_latest=latest)
        self.assertIn("aria2_tracking", task, self.output.getvalue())
        gid = task["aria2_tracking"]["cloud108"]["gid"]
        self.assertNotEqual(gid, missing)
        self.assertEqual(self.terminal_status(gid)["status"], "complete", self.output.getvalue())
        plugin.run(task, account=account, tree=False)
        self.assertTrue(task["aria2_video_sizes"][key]["confirmed"], self.output.getvalue())
        self.assertEqual(task["aria2_video_sizes"][key]["gid"], gid)

        plugin.run(task, account=account, tree=False, manual_latest=latest)
        account.download.assert_called_once_with(["cloud108"])
        account.ls_dir.assert_not_called()
        self.assertNotIn("aria2_pending", task)
        self.assertNotIn("aria2_tracking", task)
        self.assertEqual(task["aria2_video_sizes"][previous_key], previous)
        self.assertEqual(list(folder.iterdir()), [folder / name])
        self.assertEqual((folder / name).read_bytes(), sample)
        self.assertEqual(plugin._make_rpc_request("aria2.getGlobalOption")["result"]["dir"], initial_dir)
        stats = plugin._make_rpc_request("aria2.getGlobalStat")["result"]
        self.assertEqual((stats["numActive"], stats["numWaiting"], stats["numStoppedTotal"]), ("0", "0", "1"))

    def test_managed_download_publishes_only_after_review_and_preserves_conflicts(self):
        os.environ["QAS_ARIA2_STAGE_NEW"] = "1"
        folder = self.root / "downloads" / "cartoon"
        account = Mock(cookie="integration-only", USER_AGENT="qas-test")
        for conflict in (False, True):
            name = "other.mp4" if conflict else "sample.mp4"
            target = folder / name
            temp = folder / (name + ".qas.part")
            account.download.return_value = ({"code": 0, "data": [{"fid": "sample",
                "download_url": f"http://127.0.0.1:{self.server.server_port}/sample.mp4"}]}, "")
            task = {"taskname": "sample", "savepath": "/cartoon", "addition": {"aria2": {}},
                    "aria2_pending": {"sample": {"path": "/cartoon/" + name, "size": len(self.sample)}}}
            self.plugin.run(task, account=account)
            gid = task["aria2_tracking"]["sample"]["gid"]
            self.assertEqual(self.terminal_status(gid)["status"], "complete")
            self.assertFalse(target.exists())
            self.assertEqual(temp.read_bytes(), self.sample)
            if conflict:
                target.write_bytes(b"existing")
            self.plugin.run(task, account=account)
            if conflict:
                self.assertEqual(target.read_bytes(), b"existing")
                self.assertEqual(temp.read_bytes(), self.sample)
                self.assertNotIn("aria2_video_sizes", task)
            else:
                self.assertEqual(target.read_bytes(), self.sample)
                self.assertFalse(temp.exists())
                self.assertNotIn("aria2_tracking", task)
                self.assertTrue(next(iter(task["aria2_video_sizes"].values()))["confirmed"])

    def test_existing_file_downloads_through_real_rpc_and_is_not_submitted_twice(self):
        root, sample, server, plugin = self.root, self.sample, self.server, self.plugin
        output, log_path = self.output, self.log_path
        account = Mock(cookie="integration-only", USER_AGENT="quark-auto-save-test")
        account.savepath_fid = {"/saved/series": "folder"}
        account.ls_dir.return_value = {"code": 0, "data": {"list": [
            {"fid": "sample", "file_name": "sample.mp4", "dir": False, "size": len(sample)},
            {"fid": "subtitle", "file_name": "sample.srt", "dir": False}]}}
        account.download.return_value = ({"code": 0, "data": [{"fid": "sample",
            "download_url": f"http://127.0.0.1:{server.server_port}/sample.mp4"}]}, "")
        task = {"savepath": "/saved/series", "addition": {"aria2": {
            "auto_download": True, "download_existing": True, "download_subdir": False, "save_path": "cartoon"}}}
        plugin.run(task, account=account, tree=False)
        deadline, stopped = time.monotonic() + 15, []
        while time.monotonic() < deadline:
            stopped = plugin._make_rpc_request("aria2.tellStopped", [0, 10]).get("result", [])
            if stopped:
                break
            time.sleep(0.05)
        self.assertEqual([item["status"] for item in stopped], ["complete"],
                         output.getvalue() + log_path.read_text(errors="replace"))
        destination = root / "downloads" / "cartoon" / "sample.mp4"
        self.assertEqual(destination.read_bytes(), sample)
        plugin.run(task, account=account, tree=False)
        account.download.assert_called_once_with(["sample"])
        account.ls_dir.assert_called_once_with("folder")
        self.assertFalse(task["addition"]["aria2"]["download_existing"])
        status = plugin._make_rpc_request("aria2.getGlobalStat")
        self.assertIn("result", status, output.getvalue() + log_path.read_text(errors="replace"))
        stats = status["result"]
        self.assertEqual((stats["numActive"], stats["numWaiting"], stats["numStoppedTotal"]), ("0", "0", "1"))
        self.assertEqual([path.name for path in destination.parent.iterdir()], ["sample.mp4"])

        larger = sample * 2
        (root / "sample.mkv").write_bytes(larger)
        task["addition"]["aria2"]["download_existing"] = True
        account.ls_dir.return_value["data"]["list"].append({
            "fid": "larger", "file_name": "sample.mkv", "dir": False, "size": len(larger),
        })
        account.download.return_value = ({"code": 0, "data": [{"fid": "larger",
            "download_url": f"http://127.0.0.1:{server.server_port}/sample.mkv"}]}, "")
        plugin.run(task, account=account, tree=False)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            stopped = plugin._make_rpc_request("aria2.tellStopped", [0, 10]).get("result", [])
            if len(stopped) >= 2:
                break
            time.sleep(0.05)
        self.assertEqual([item["status"] for item in stopped], ["complete", "complete"], output.getvalue())
        plugin.run(task, account=account, tree=False)
        self.assertEqual((destination.parent / "sample.mkv").read_bytes(), larger)
        self.assertEqual([p.name for p in destination.parent.iterdir()], ["sample.mkv"])

        task["addition"]["aria2"]["download_existing"] = True
        plugin.run(task, account=account, tree=False)
        self.assertEqual(account.download.call_count, 2, output.getvalue())

        # 让同一实例先拒绝旧直链，再为同一网盘文件提供有效地址。
        account.download.reset_mock()
        account.download.side_effect = [
            ({"code": 0, "data": [{"fid": "refresh", "file_name": "refresh.mp4", "size": len(sample),
              "download_url": f"http://127.0.0.1:{server.server_port}/{source}.mp4"}]}, "")
            for source in ("expired", "sample")
        ]
        task["aria2_pending"] = {"refresh": {"path": "/saved/series/refresh.mp4", "size": len(sample)}}
        task["addition"]["aria2"]["pause"] = True
        plugin.run(task, account=account)
        first = task["aria2_tracking"]["refresh"]
        missing = "ffffffffffffffff"
        self.assertTrue(plugin._missing_gid(plugin.statuses_by_gid([missing], ["status"])[missing]))
        batch = plugin.statuses_by_gid([first["gid"], missing], ["status"])
        self.assertEqual(batch[first["gid"]]["result"]["status"], "paused")
        self.assertTrue(plugin._missing_gid(batch[missing]))
        options = plugin._make_rpc_request("aria2.getOption", [first["gid"]])["result"]
        self.assertEqual({key: options[key] for key in ("split", "max-connection-per-server", "max-tries",
                          "timeout", "connect-timeout", "retry-wait", "lowest-speed-limit")}, {
            "split": "4", "max-connection-per-server": "4", "max-tries": "3", "timeout": "30",
            "connect-timeout": "15", "retry-wait": "5", "lowest-speed-limit": "1024"})

        task["addition"]["aria2"]["pause"] = False
        plugin._make_rpc_request("aria2.unpause", [first["gid"]])
        self.assertEqual(self.terminal_status(first["gid"])["errorCode"], "22")
        first["submitted_at"] -= 60
        plugin.run(task, account=account)
        second = task["aria2_tracking"]["refresh"]
        self.assertNotEqual(second["gid"], first["gid"])
        self.assertEqual(self.terminal_status(second["gid"])["status"], "complete")
        plugin.run(task, account=account)
        self.assertNotIn("aria2_tracking", task)
        self.assertNotIn("aria2_pending", task)
        self.assertEqual(account.download.call_count, 2)
        self.assertEqual((destination.parent / "refresh.mp4").read_bytes(), sample)
