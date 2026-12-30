import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
with contextlib.redirect_stdout(io.StringIO()):
    import run as web
from run_manager import RunManager, redact, now


class RunFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config_path = self.root / "config.json"
        self.config = {"webui": {"username": "test", "password": "private-password"},
                       "cookie": ["__puus=private-cookie; __pus=another-cookie"],
                       "plugins": {"aria2": {"secret": "private-rpc"}}, "tasklist": []}
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.script = self.root / "fixture.py"
        self.script.write_text("print('finished')\n", encoding="utf-8")
        self.managers = []
        self.addCleanup(self.stop_managers)

    def stop_managers(self):
        for manager in self.managers:
            manager.close()
        for manager in self.managers:
            until = time.monotonic() + 5
            while manager.processes and time.monotonic() < until:
                with manager.condition:
                    manager.condition.wait(0.05)

    def manager(self, timeout=5):
        manager = RunManager(str(self.config_path), sys.executable, str(self.script), timeout)
        self.managers.append(manager)
        return manager

    def finish(self, manager, run_id):
        until = time.monotonic() + 5
        while time.monotonic() < until:
            result = manager.get(run_id)
            if result["finished_at"]:
                return result
            with manager.condition:
                manager.condition.wait(0.05)
        self.fail("background run did not finish")


class BackgroundRunTests(RunFixture):
    def test_only_internal_download_checks_set_the_followup_flag(self):
        self.script.write_text("import os\nprint('check='+os.environ.get('QAS_CHECK_DOWNLOADS','0'))\n"
                               "print('recover='+os.environ.get('QAS_RECOVER_TLS','0'))\n", encoding="utf-8")
        manager = self.manager()
        with patch.dict(os.environ, {"QAS_CHECK_DOWNLOADS": "1", "QAS_RECOVER_TLS": "1"}):
            for trigger in ("downloads", "manual", "scheduled", "https_recovery"):
                started, record = manager.start({}, trigger=trigger)
                self.assertTrue(started)
                result = self.finish(manager, record["id"])
                self.assertIn("check=" + ("1" if trigger == "downloads" else "0"), str(result["logs"]))
                self.assertIn("recover=" + ("1" if trigger == "https_recovery" else "0"), str(result["logs"]))

    def test_https_recovery_uses_clean_environment_private_timeout_and_redacted_history(self):
        flags = ("TASKLIST", "QUARK_TEST", "COOKIE", "PUSH_CONFIG", "QUARK_COOKIE",
                 "QAS_RUN_PAYLOAD", "QAS_MANUAL_RUN", "QAS_CHECK_DOWNLOADS")
        self.script.write_text(
            "import json, os\n"
            f"assert not set({flags!r}).intersection(os.environ)\n"
            "assert os.environ['QAS_RECOVER_TLS'] == os.environ['QAS_RUN_PROGRESS'] == '1'\n"
            "assert os.environ['QAS_ARIA2_LOCAL_DIR'] == '/user-mount'\n"
            "print('QAS_PROGRESS: '+json.dumps({'stage':'download','task':'读取配置','source':'HTTPS',"
            "'query':'private-cookie'}))\n"
            "print('private-password private-rpc https://dl-test.drive.quark.cn/movie?token=hidden-text')\n",
            encoding="utf-8")
        manager = self.manager()
        for payload in ({"tasklist": []}, {"quark_test": True}, {"discovery_id": "anime:1"}):
            with self.assertRaises(ValueError):
                manager.start(payload, trigger="https_recovery")
        with patch.dict(os.environ, dict.fromkeys(flags, "stale"), QAS_ARIA2_LOCAL_DIR="/user-mount"), \
                patch("run_manager.threading.Timer", wraps=threading.Timer) as timer:
            started, run = manager.start({}, trigger="https_recovery")
            self.assertTrue(started)
            result = self.finish(manager, run["id"])
            from scripts.recover_aria2_tls import recovery_timeout
            self.assertEqual(timer.call_args.args[0], recovery_timeout(10**12) + 300)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((result["trigger"], result["task"]), ("https_recovery", "HTTPS 下载恢复"))
        self.assertEqual((result["stage"], result["source"], result["query"]), ("download", "HTTPS", "[已隐藏]"))
        self.assertIn("[下载链接已隐藏]", result["logs"][0]["text"])
        persisted = (manager.directory / (run["id"] + ".json")).read_text(encoding="utf-8")
        for value in ("private-password", "private-rpc", "private-cookie", "hidden-text"):
            self.assertNotIn(value, persisted)

    def test_https_recovery_and_normal_runs_overlap_but_each_has_one_owner(self):
        self.script.write_text(
            "import os,sys,time\nfrom pathlib import Path\n"
            "name = 'recovery' if os.getenv('QAS_RECOVER_TLS') else 'normal'\n"
            "until = time.monotonic() + 4\n"
            "while not Path(sys.argv[1]).with_name(name).exists() and time.monotonic() < until: time.sleep(.01)\n",
            encoding="utf-8")
        first, other = self.manager(), self.manager()
        started, manual = first.start({})
        self.assertTrue(started)
        started, recovery = other.start({}, trigger="https_recovery")
        self.assertTrue(started)
        self.assertIsNone(first._take_gate(".recovery.lock"))
        self.assertIsNone(other._take_gate())
        for owner, trigger, active in ((first, "https_recovery", recovery), (other, "downloads", manual)):
            started, existing = owner.start({}, trigger=trigger)
            self.assertFalse(started)
            self.assertEqual(existing["id"], active["id"])
        (self.root / "normal").touch()
        self.assertEqual(self.finish(first, manual["id"])["status"], "succeeded")
        started, scheduled = other.start({}, trigger="scheduled")
        self.assertTrue(started)
        self.assertEqual(self.finish(other, scheduled["id"])["status"], "succeeded")
        with self.subscription_worker(), patch("run_manager.MAX_QUEUED", 1):
            _, queued = first.start({"discovery_id": "anime:one"}, trigger="discovery")
            self.assertEqual(self.finish(first, queued["id"])["status"], "succeeded")
        self.assertIsNone(other.get(recovery["id"])["finished_at"])
        (self.root / "recovery").touch()
        self.assertEqual(self.finish(other, recovery["id"])["status"], "succeeded")

    def test_restart_checks_normal_and_recovery_locks_independently(self):
        manager = self.manager()
        for n, (held, live, stale) in enumerate(((".active.lock", "scheduled", "https_recovery"),
                                                 (".recovery.lock", "https_recovery", "manual"))):
            with self.subTest(held=held):
                gate = manager._take_gate(held)
                self.assertIsNotNone(gate)
                try:
                    for i, trigger in enumerate((live, stale)):
                        manager._persist({"id": f"{n * 2 + i:032x}", "trigger": trigger, "status": "running",
                                          "created_at": now(), "cursor": 0, "logs": []})
                    restarted = self.manager()
                    self.assertEqual(restarted.get(f"{n * 2:032x}")["status"], "running")
                    self.assertEqual(restarted.get(f"{n * 2 + 1:032x}")["status"], "interrupted")
                finally:
                    manager._release_gate(gate)

    def test_https_recovery_timeout_releases_its_gate(self):
        self.script.write_text("import time\ntime.sleep(2)\n", encoding="utf-8")
        manager = self.manager()
        with patch("run_manager.RECOVERY_TIMEOUT", 0.1):
            _, run = manager.start({}, trigger="https_recovery")
            result = self.finish(manager, run["id"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("超过 0.1 秒", result["error"])
        self.script.write_text("print('done')", encoding="utf-8")
        started, run = manager.start({}, trigger="https_recovery")
        self.assertTrue(started)
        self.assertEqual(self.finish(manager, run["id"])["status"], "succeeded")

    def test_manual_refresh_marker_does_not_leak_into_scheduled_or_subscription_runs(self):
        self.script.write_text("import os\nprint('manual-refresh='+os.environ.get('QAS_MANUAL_RUN','0'))\n", encoding="utf-8")
        manager = self.manager()
        with patch.dict(os.environ, {"QAS_MANUAL_RUN": "1"}), self.subscription_worker():
            for trigger, payload, marker in [("manual", {}, "1"), ("scheduled", {}, "0"),
                                             ("discovery", {"discovery_id": "anime:123"}, "0"),
                                             ("manual", {"quark_test": True}, "0")]:
                with self.subTest(trigger=trigger, payload=payload):
                    started, record = manager.start(payload, trigger=trigger)
                    self.assertTrue(started)
                    result = self.finish(manager, record["id"])
                    self.assertIn("manual-refresh=" + marker, str(result["logs"]))

    @contextlib.contextmanager
    def subscription_worker(self):
        original = subprocess.Popen
        def launch(command, *args, **kwargs):
            command = list(command)
            command[2] = str(self.script)
            return original(command, *args, **kwargs)
        with patch("run_manager.subprocess.Popen", side_effect=launch):
            yield

    def test_subscriptions_queue_in_order_while_another_task_runs(self):
        self.script.write_text(
            "import os,json,time\n"
            "print(json.loads(os.environ.get('QAS_RUN_PAYLOAD','{}')).get('discovery_id','manual'))\n"
            "time.sleep(0.15)\n", encoding="utf-8")
        manager = self.manager()
        with self.subscription_worker():
            _, manual = manager.start({})
            first = manager.start({"discovery_id": "anime:1"})[1]
            second = manager.start({"discovery_id": "anime:2"})[1]
            duplicate = manager.start({"discovery_id": "anime:2"})[1]
            self.assertEqual(second["id"], duplicate["id"])
            self.assertEqual(second["status"], "queued")
            self.assertNotIn("payload", manager.get(second["id"]))
            last = self.finish(manager, second["id"])
            middle = manager.get(first["id"])
            self.assertEqual(last["status"], "succeeded")
            self.assertGreaterEqual(middle["started_at"], manager.get(manual["id"])["finished_at"])
            self.assertGreaterEqual(last["started_at"], middle["finished_at"])
            self.assertEqual(last["logs"][0]["text"], "anime:2")

    def test_saved_manual_queue_resumes_by_identity_and_skips_changed_or_deleted_tasks(self):
        tasks = [dict(taskname="同名作品", shareurl=f"https://pan.quark.cn/s/private-{n}", savepath=f"/{n}")
                 for n in range(4)]
        self.config["tasklist"] = [dict(task, runweek=[], enddate="2000-01-01",
                                        aria2_tracking={"hidden": "private-receipt"}) for task in tasks]
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.script.write_text(
            "import os,json\n"
            "task, = json.loads(os.environ['TASKLIST'])\n"
            "assert not set(task).intersection({'runweek', 'enddate', 'aria2_tracking'})\n"
            "print(task['savepath'], os.environ['QAS_MANUAL_RUN'])\n", encoding="utf-8")
        manager = self.manager()
        with patch.object(manager, "_ensure_queue_worker"):
            queue = [manager.start({"tasklist": [task], **({"source_mode": "original"} if n == 3 else {})})[1]
                     for n, task in enumerate(tasks)]
        manager.close()
        for n, row in enumerate(queue):
            self.assertEqual(row["task_index"], n)
            self.assertNotIn("manual_key", row)
            text = (manager.directory / (row["id"] + ".json")).read_text(encoding="utf-8")
            self.assertNotIn("private-", text)
            self.assertNotIn("shareurl", text)
        first, changed, removed, last = self.config["tasklist"]
        self.config["tasklist"] = [last, dict(changed, shareurl="replacement"), first]
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        restarted = self.manager()
        rows = [self.finish(restarted, run["id"]) for run in queue]
        self.assertEqual([row["status"] for row in rows], ["succeeded", "failed", "failed", "succeeded"])
        self.assertEqual(rows[0]["logs"][0]["text"], "/0 1")
        self.assertEqual(rows[3]["logs"][0]["text"], "/3 original")
        for row in rows[1:3]:
            self.assertIsNone(row["started_at"])
            self.assertIn("已删除", row["error"])
        self.assertGreaterEqual(rows[3]["started_at"], rows[2]["finished_at"])

    def test_two_managers_share_fifo_with_subscriptions_and_in_memory_tasks(self):
        self.script.write_text(
            "import os,json\n"
            "task = json.loads(os.environ.get('TASKLIST', '[{}]'))[0]\n"
            "print(task.get('pattern', 'subscription'))\n", encoding="utf-8")
        task = dict(taskname="临时任务", shareurl="https://pan.quark.cn/s/private-link", pattern="unsaved")
        first, second = self.manager(), self.manager()
        with self.subscription_worker():
            gate = first._take_gate()
            try:
                one = first.start({"tasklist": [task]})[1]
                duplicate = second.start({"tasklist": [task], "source_mode": "original"})[1]
                self.assertEqual(duplicate["id"], one["id"])
                self.assertNotIn("task_index", one)
                self.assertNotIn("unsaved", (first.directory / (one["id"] + ".json")).read_text(encoding="utf-8"))
                two = second.start({"discovery_id": "anime:middle"}, trigger="discovery")[1]
                task.update(taskname="另一个任务", pattern="another")
                three = second.start({"tasklist": [task], "source_mode": "original"})[1]
            finally:
                first._release_gate(gate)
            runs = [self.finish(first, run["id"]) for run in (one, two, three)]
        self.assertEqual([run["logs"][0]["text"] for run in runs], ["unsaved", "subscription", "another"])
        for before, after in zip(runs, runs[1:]):
            self.assertGreaterEqual(after["started_at"], before["finished_at"])
        self.assertEqual(list(first.directory.glob(".manual-*.lock")), [])

    def test_unsaved_task_shutdown_never_runs_another_task_in_its_place(self):
        manager = self.manager()
        with patch.object(manager, "_ensure_queue_worker"):
            _, queued = manager.start({"tasklist": [{"taskname": "临时任务", "pattern": "private-edit"}]})
        manager.close()
        restarted = self.manager()
        self.assertEqual(restarted.get(queued["id"])["status"], "interrupted")
        self.assertNotIn("private-edit", (manager.directory / (queued["id"] + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(list(manager.directory.glob(".manual-*.lock")), [])
        started, scheduled = restarted.start({}, trigger="scheduled")
        self.assertTrue(started)
        self.finish(restarted, scheduled["id"])

    def test_schedule_and_downloads_cannot_jump_an_incoming_manual_task(self):
        manager = self.manager()
        with manager._take_gate(".queue.lock"):
            for trigger in ("scheduled", "downloads", "manual"):
                self.assertEqual(manager.start({}, trigger=trigger), (False, None))
            started, recovery = manager.start({}, trigger="https_recovery")
            self.assertTrue(started)
            self.assertEqual(self.finish(manager, recovery["id"])["status"], "succeeded")

    def test_download_logs_refreshes_once_and_keeps_only_recent_review_and_recovery_text(self):
        from datetime import datetime, timedelta, timezone
        manager = self.manager()
        start = datetime.now(timezone.utc)
        for n in range(153):
            stamp = (start - timedelta(seconds=n)).isoformat()
            manager._persist({"id": f"{n:032x}", "status": "succeeded", "task": "下载",
                              "trigger": "manual" if n == 0 else "https_recovery" if n % 2 else "downloads",
                              "query": f"文件{n}.mp4", "source": "HTTPS 直下",
                              "created_at": stamp, "finished_at": stamp, "cursor": 2,
                              "logs": [{"cursor": 1, "text": str(n)}, {"cursor": 2, "text": "结束"}]})
        with patch.object(manager, "_refresh_other_runs", wraps=manager._refresh_other_runs) as refresh:
            rows = manager.download_logs()
        refresh.assert_called_once()
        self.assertEqual(len(rows), 150)
        self.assertEqual(set(rows[0]), {"id", "task", "trigger", "query", "source", "created_at", "finished_at", "status", "logs"})
        self.assertEqual((rows[0]["query"], rows[0]["source"]), ("文件1.mp4", "HTTPS 直下"))
        self.assertEqual(rows[0]["trigger"], "https_recovery")
        self.assertEqual(rows[0]["logs"], ["1", "结束"])
        self.assertEqual(rows[-1]["trigger"], "downloads")
        self.assertEqual(rows[-1]["logs"], ["150", "结束"])

    def test_pending_search_does_not_block_next_subscription(self):
        self.script.write_text("import os,json\np=json.loads(os.environ['QAS_RUN_PAYLOAD'])\n"
                               "raise SystemExit(75 if p['discovery_id']=='anime:1' else 0)\n", encoding="utf-8")
        manager = self.manager()
        with self.subscription_worker():
            first = manager.start({"discovery_id": "anime:1"})[1]
            second = manager.start({"discovery_id": "anime:2"})[1]
            self.assertEqual(self.finish(manager, second["id"])["status"], "succeeded")
            self.assertEqual(manager.get(first["id"])["status"], "waiting")

    def test_queue_preparation_and_log_write_failure_release_gate(self):
        manager = self.manager()
        with patch.object(manager, "_ensure_queue_worker"):
            _, first = manager.start({"discovery_id": "anime:broken"})
            _, second = manager.start({"discovery_id": "anime:next"})
        row = manager.records[first["id"]]
        row["payload"] = {"unexpected": True}
        manager._persist(row)
        persist = manager._persist
        def disk_failure(record):
            if record["id"] == first["id"] and record["status"] == "failed":
                raise OSError("disk full")
            return persist(record)
        with self.subscription_worker(), patch.object(manager, "_persist", side_effect=disk_failure):
            with manager.condition:
                manager._ensure_queue_worker()
            self.assertEqual(self.finish(manager, second["id"])["status"], "succeeded")
            self.assertEqual(manager.get(first["id"])["status"], "failed")
        gate = manager._take_gate()
        self.assertIsNotNone(gate)
        manager._release_gate(gate)

    def test_restart_resumes_queued_subscriptions_without_cookie_snapshots(self):
        manager = self.manager()
        with patch.object(manager, "_ensure_queue_worker"):
            _, queued = manager.start({"discovery_id": "anime:resume"})
        manager.close()
        persisted = (manager.directory / (queued["id"] + ".json")).read_text(encoding="utf-8")
        self.assertNotIn("private-cookie", persisted)
        with self.subscription_worker():
            restarted = self.manager()
            self.assertEqual(self.finish(restarted, queued["id"])["status"], "succeeded")

    def test_two_managers_do_not_execute_the_same_queued_subscription_twice(self):
        self.script.write_text("import time\nprint('once')\ntime.sleep(0.15)\n", encoding="utf-8")
        first, second = self.manager(), self.manager()
        with self.subscription_worker():
            _, row = first.start({"discovery_id": "anime:one"})
            _, row2 = second.start({"discovery_id": "anime:two"})
            self.finish(second, row2["id"])
            self.assertEqual(self.finish(first, row["id"])["logs"], [{"cursor": 1, "text": "once"}])
            self.assertEqual(second.get(row2["id"])["logs"], [{"cursor": 1, "text": "once"}])

    def test_simultaneous_managers_enqueue_one_record_for_the_same_subscription(self):
        first, second = self.manager(), self.manager()
        writing, other_refreshed = threading.Event(), threading.Event()
        original_persist, original_refresh = first._persist, second._refresh_other_runs

        def delayed_persist(record):
            writing.set()
            self.assertTrue(other_refreshed.wait(timeout=3))
            original_persist(record)

        def refreshed():
            original_refresh()
            other_refreshed.set()

        with patch.object(first, "_persist", side_effect=delayed_persist), \
                patch.object(second, "_refresh_other_runs", side_effect=refreshed), \
                patch.object(first, "_ensure_queue_worker"), patch.object(second, "_ensure_queue_worker"), \
                ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(first.start, {"discovery_id": "anime:same"})
            self.assertTrue(writing.wait(timeout=3))
            two = pool.submit(second.start, {"discovery_id": "anime:same"})
            accepted_one, row_one = one.result(timeout=5)
            accepted_two, row_two = two.result(timeout=5)
        self.assertTrue(accepted_one and accepted_two)
        self.assertEqual(row_one["id"], row_two["id"])
        self.assertEqual(len(list(first.directory.glob("*.json"))), 1)

    def test_queue_write_failure_does_not_leave_a_dead_subscription_or_hold_the_gate(self):
        manager, other = self.manager(), self.manager()
        with patch.object(manager, "_persist", side_effect=OSError("private-password")):
            with self.assertRaises(OSError):
                manager.start({"discovery_id": "anime:retry"})
        self.assertEqual(manager.list(), [])
        self.assertEqual(list(manager.directory.glob("*.json")), [])
        with self.subscription_worker():
            accepted, row = other.start({"discovery_id": "anime:retry"})
            self.assertTrue(accepted)
            self.assertEqual(self.finish(other, row["id"])["status"], "succeeded")

    def test_queue_thread_start_failure_is_reported_and_can_be_retried(self):
        manager, other = self.manager(), self.manager()
        with patch("run_manager.threading.Thread.start", side_effect=RuntimeError("private-password")):
            with self.assertRaises(RuntimeError):
                manager.start({"discovery_id": "anime:retry"})
        failed = other.list()[0]
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(failed["finished_at"])
        self.assertNotIn("private-password", json.dumps(failed))
        self.assertNotIn("payload", json.loads((manager.directory / (failed["id"] + ".json")).read_text(encoding="utf-8")))
        with self.subscription_worker():
            accepted, row = other.start({"discovery_id": "anime:retry"})
            self.assertTrue(accepted)
            self.assertEqual(self.finish(other, row["id"])["status"], "succeeded")

    def test_real_subprocess_progress_incremental_output_and_secret_redaction(self):
        self.script.write_text(
            "import json, os, sys, time\n"
            "config=json.load(open(sys.argv[1]))\n"
            "print('Cookie: '+config['cookie'][0], flush=True)\n"
            "print(config['webui']['password']+' '+config['plugins']['aria2']['secret'], flush=True)\n"
            "print('https://dl-pc-zb.drive.quark.cn/path/private?token=unsafe', flush=True)\n"
            "print('https://user:pass@search.example/path?api_key=unsafe', flush=True)\n"
            "assert os.environ['QAS_RUN_PROGRESS']=='1'\n"
            "print('QAS_PROGRESS: '+json.dumps({'stage':'search','task':'测试作品','source':'Google','query':'测试作品 02'}), flush=True)\n"
            "print('QAS_PROGRESS: '+json.dumps({'stage':'made-up-status','status':'failed'}), flush=True)\n"
            "time.sleep(0.15)\n"
            "print('仍有中间缺集 [2]')\n", encoding="utf-8")
        manager = self.manager()
        started, run = manager.start({})
        self.assertTrue(started)
        result = self.finish(manager, run["id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["warning"])
        self.assertEqual((result["stage"], result["source"], result["query"]), ("search", "Google", "测试作品 02"))
        rendered = json.dumps(result, ensure_ascii=False)
        persisted = (manager.directory / (run["id"] + ".json")).read_text(encoding="utf-8")
        for value in ("private-password", "private-cookie", "another-cookie", "private-rpc", "token=unsafe", "api_key=unsafe", "user:pass", "QAS_PROGRESS"):
            self.assertNotIn(value, rendered + persisted)
        self.assertEqual(manager.get(run["id"], result["cursor"])["logs"], [])
        self.assertEqual(manager.get(run["id"], 1)["logs"][0]["cursor"], 2)
        self.assertIn("[下载链接已隐藏]", rendered)

    def test_unsubmitted_video_marks_the_run_with_a_warning(self):
        self.script.write_text("print('Aria2下载: 旧版下载记录已失效，本轮未提交 测试.mp4')\n", encoding="utf-8")
        manager = self.manager()
        _, run = manager.start({})
        result = self.finish(manager, run["id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["warning"])

    def test_manual_and_scheduled_runs_share_exclusion_lock(self):
        self.script.write_text("import time\nprint('started', flush=True)\ntime.sleep(0.3)\n", encoding="utf-8")
        manager = self.manager()
        started, run = manager.start({})
        self.assertTrue(started)
        second_started, second = manager.start({}, trigger="scheduled")
        self.assertFalse(second_started)
        self.assertEqual(second["id"], run["id"])
        other_manager = self.manager()
        self.assertFalse(other_manager.start({})[0])
        self.assertEqual(self.finish(manager, run["id"])["status"], "succeeded")
        self.assertEqual(other_manager.get(run["id"])["status"], "succeeded")
        started, scheduled = manager.start({}, trigger="scheduled")
        self.assertTrue(started)
        self.assertEqual(self.finish(manager, scheduled["id"])["trigger"], "scheduled")

    def test_preexisting_managers_discover_new_runs_created_by_each_other(self):
        self.script.write_text("import time\ntime.sleep(0.2)\nprint('done')\n", encoding="utf-8")
        first, second = self.manager(), self.manager()
        _, run = first.start({})
        self.assertEqual(second.list()[0]["id"], run["id"])
        started, active = second.start({})
        self.assertFalse(started)
        self.assertEqual(active["id"], run["id"])
        self.finish(first, run["id"])
        self.assertEqual(second.get(run["id"])["status"], "succeeded")
        _, next_run = second.start({}, trigger="scheduled")
        self.assertIsNotNone(first.get(next_run["id"]))
        self.assertEqual(self.finish(second, next_run["id"])["status"], "succeeded")

    def test_timeout_and_failure_are_persisted(self):
        for script, timeout, expected in (("import time\ntime.sleep(2)\n", 0.1, "运行超过"),
                                           ("raise SystemExit(3)\n", 5, "退出码 3")):
            with self.subTest(expected=expected):
                self.script.write_text(script, encoding="utf-8")
                manager = self.manager(timeout)
                _, run = manager.start({})
                result = self.finish(manager, run["id"])
                self.assertEqual(result["status"], "failed")
                self.assertIn(expected, result["error"])
                self.assertIsNotNone(result["finished_at"])

    def test_process_start_failure_releases_execution_lock(self):
        manager = self.manager()
        with patch("run_manager.subprocess.Popen", side_effect=OSError("private-password")):
            _, run = manager.start({})
            result = self.finish(manager, run["id"])
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("private-password", json.dumps(result))
        started, next_run = manager.start({})
        self.assertTrue(started)
        self.assertEqual(self.finish(manager, next_run["id"])["status"], "succeeded")

    def test_thread_start_failure_does_not_leave_persisted_queued_run(self):
        manager, other = self.manager(), self.manager()
        with patch("run_manager.threading.Thread.start", side_effect=RuntimeError("private-password")):
            with self.assertRaises(RuntimeError):
                manager.start({})
        failed = manager.list()[0]
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(failed["finished_at"])
        self.assertNotIn("private-password", json.dumps(failed))
        self.assertEqual(other.get(failed["id"])["status"], "failed")
        started, run = other.start({})
        self.assertTrue(started)
        self.assertEqual(self.finish(other, run["id"])["status"], "succeeded")

    @unittest.skipUnless(os.name == "nt", "Windows atomic replacement sharing semantics")
    def test_temporary_log_read_lock_does_not_fail_or_cancel_running_process(self):
        self.script.write_text("print('completed')\n", encoding="utf-8")
        manager = self.manager()
        replace, conflicts = os.replace, []
        def locked_once(source, destination):
            record = json.loads(Path(source).read_text(encoding="utf-8"))
            if record["status"] == "running" and not conflicts:
                conflicts.append(True)
                raise PermissionError("simulated concurrent log read")
            return replace(source, destination)
        with patch("run_manager.os.replace", side_effect=locked_once):
            _, run = manager.start({})
            result = self.finish(manager, run["id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(conflicts, [True])
        self.assertIn("completed", [line["text"] for line in result["logs"]])

    def test_restart_marks_active_record_interrupted_and_keeps_recent_history_beyond_twenty(self):
        manager = self.manager()
        _, run = manager.start({})
        record = self.finish(manager, run["id"])
        for number in range(22):
            row = {**record, "id": f"{number:032x}", "created_at": f"2026-01-{number + 1:02d}", "logs": []}
            row["status"] = "running" if number == 21 else "succeeded"
            (manager.directory / (row["id"] + ".json")).write_text(json.dumps(row), encoding="utf-8")
        restarted = self.manager()
        self.assertEqual(len(restarted.list()), 23)
        self.assertEqual(restarted.get(f"{21:032x}")["status"], "interrupted")
        self.assertEqual(len(list(manager.directory.glob("*.json"))), 23)

    def test_history_expiry_uses_finish_time_and_saved_days_without_deleting_active_runs(self):
        from datetime import datetime, timedelta, timezone
        manager = self.manager()
        def stamp(days):
            return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = []
        for number, status, ended in [(1, "succeeded", stamp(8)), (2, "failed", stamp(2)),
                                      (3, "waiting", stamp(8)), (4, "running", stamp(8)),
                                      (5, "queued", stamp(8)), (6, "succeeded", now())]:
            row = {"id": f"{number:032x}", "status": status, "created_at": stamp(30),
                   "finished_at": ended, "logs": [], "cursor": 0}
            manager.records[row["id"]] = row
            manager._persist(row)
            rows.append(row)
        manager.prune()
        self.assertEqual(set(manager.records), {row["id"] for row in rows[1:] if row is not rows[2]})
        self.config["run_history"] = {"retention_days": 1}
        self.config_path.write_text(json.dumps(self.config))
        manager.prune()
        self.assertEqual(set(manager.records), {row["id"] for row in rows[3:]})
        self.assertEqual(len(list(manager.directory.glob("*.json"))), 3)

    def test_invalid_retention_does_not_delete_history(self):
        manager = self.manager()
        row = {"id": "f" * 32, "status": "succeeded", "created_at": "2000-01-01",
               "finished_at": "2000-01-01", "logs": [], "cursor": 0}
        manager.records[row["id"]] = row
        manager._persist(row)
        self.config["run_history"] = {"retention_days": 0}
        self.config_path.write_text(json.dumps(self.config))
        manager.prune()
        self.assertTrue((manager.directory / (row["id"] + ".json")).exists())

    def test_log_window_has_stable_cursor_and_truncation_indicator(self):
        self.script.write_text("for number in range(10): print('line '+str(number))\n", encoding="utf-8")
        manager = self.manager()
        with patch("run_manager.MAX_LINES", 3):
            _, run = manager.start({})
            result = self.finish(manager, run["id"])
        self.assertEqual(len(result["logs"]), 3)
        self.assertEqual((result["first_cursor"], result["cursor"]), (8, 10))
        self.assertTrue(result["truncated"])
        self.assertFalse(manager.get(run["id"], 7)["truncated"])

    def test_redaction_hides_unconfigured_sensitive_assignments(self):
        for text in ("stoken=temporary-secret", '"authorization": "Bearer temp-secret"',
                     "password: runtime-secret", "Cookie: runtime-cookie", "__puus=runtime-cookie"):
            self.assertIn("[已隐藏]", redact(text))
            self.assertNotIn(text.split()[-1], redact(text))

    def test_oversized_output_line_is_discarded_without_unbounded_capture(self):
        self.script.write_text("print('x'*100000+'private-password')\nprint('end')\n", encoding="utf-8")
        manager = self.manager()
        _, run = manager.start({})
        result = self.finish(manager, run["id"])
        self.assertEqual([line["text"] for line in result["logs"]], ["[过长日志行已隐藏]", "end"])


class BackgroundRunApiTests(RunFixture):
    def setUp(self):
        super().setUp()
        for name, value in (("CONFIG_PATH", str(self.config_path)), ("SCRIPT_PATH", str(self.script)),
                            ("config_data", self.config), ("run_managers", {})):
            patcher = patch.object(web, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = web.app.test_client()
        with self.client.session_transaction() as session:
            session["token"] = web.get_login_token()
        self.web_manager = web.get_run_manager()
        self.managers.append(self.web_manager)

    def test_https_recovery_cannot_be_requested_by_web_clients(self):
        for route in ("/api/runs", "/run_script_now"):
            for payload in ({"trigger": "https_recovery"}, {"source_mode": "https_recovery"},
                            {"QAS_RECOVER_TLS": "1"}, {"https_recovery": True}):
                with self.subTest(route=route, payload=payload):
                    self.assertEqual(self.client.post(route, json=payload).status_code, 400)
        self.assertEqual(self.web_manager.list(), [])

    def test_routes_require_login_and_reject_unknown_parameters_and_paths(self):
        for payload in ([], {"command": "bad"}, {"config_path": "other"}, {"tasklist": "bad"},
                        {"tasklist": [1]}, {"quark_test": "true"}, {"discovery_id": "../file"},
                        {"discovery_id": "bangumi:1", "tasklist": []}):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post("/api/runs", json=payload).status_code, 400)
        self.assertEqual(self.client.get("/api/runs/unknown").status_code, 404)
        self.assertEqual(self.client.get("/api/runs/" + "a" * 32 + "?after=-1").status_code, 400)
        with self.client.session_transaction() as session:
            session.clear()
        for route, method in (("/api/runs", "get"), ("/api/runs", "post"),
                              ("/api/runs/" + "a" * 32, "get"), ("/run_script_now", "post")):
            self.assertEqual(getattr(self.client, method)(route).status_code, 401)

    def test_expired_session_can_reopen_saved_history_after_login_and_restart(self):
        run_id = "b" * 32
        self.web_manager._persist({"id": run_id, "status": "succeeded", "created_at": now(),
                                   "finished_at": now(), "logs": [{"cursor": 1, "text": "历史日志"}], "cursor": 1})
        self.assertEqual(self.client.get("/api/runs").json["data"][0]["id"], run_id)
        with self.client.session_transaction() as session:
            session.clear()
        web.run_managers.clear()
        for endpoint in ("/api/runs", f"/api/runs/{run_id}", "/api/discovery/pending"):
            response = self.client.get(endpoint)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json, {"success": False, "message": "未登录"})
        self.assertFalse(web.run_managers)
        self.assertEqual(self.client.post("/login", data=self.config["webui"]).status_code, 302)
        self.managers.append(web.get_run_manager())
        result = self.client.get(f"/api/runs/{run_id}?after=0").json["data"]
        self.assertEqual(result["logs"], [{"cursor": 1, "text": "历史日志"}])
        self.assertEqual(result["id"], run_id)
        self.assertEqual(len(self.client.get("/api/runs").json["data"]), 1)

    def test_original_submission_tracks_recovery_without_delta_or_log_rewrite(self):
        run_id, gid, direct = "c" * 32, "1234567890abcdef", "fedcba0987654321"
        name, other = "示例 (2024).S01E115.mp4", "测试.S01E15.mkv"
        lines = [{"cursor": 8, "text": f"📥 Aria2已提交: /cartoon/{name}（GID: {gid}）"},
                 {"cursor": 9, "text": f"📥 HTTPS已排队: /cartoon/{other}（编号: {direct}）"}]
        self.web_manager._persist({"id": run_id, "status": "succeeded", "created_at": now(),
                                   "finished_at": now(), "logs": lines, "cursor": 9})
        original = self.web_manager.get(run_id)
        old = dict(name=name, gid=gid, size=20, fid="private-id")
        new = dict(name=other, gid=direct, size=30, fid="private-fid", origin="direct",
                   partial=True, host="sample.drive.quark.cn", md5="a" * 32)
        task = dict(aria2_tracking={"old": old}, aria2_tls_failures={"new": new})
        self.config["tasklist"] = [task]
        route = "/api/runs/" + run_id
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=str(self.root), PLUGIN_FLAGS="",
                                     QAS_HTTPS_DIRECT_HOSTS=new["host"]))
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected RPC")))

        def detail(after):
            web.Config.write_json(self.config_path, self.config)
            data = self.client.get(f"{route}?after={after}").json["data"]
            self.assertNotIn("private", json.dumps(data))
            self.assertEqual(data["logs"], [line for line in lines if line["cursor"] > after])
            self.assertEqual(data["truncated"], after < 7)
            self.assertEqual(data["cursor"], 9)
            return data["download_results"]

        self.assertEqual(detail(0), [dict(id=gid, name=name, direct=False, state="tracking"),
                                      dict(id=direct, name=other, direct=True, state="pending")])
        self.assertEqual(web.tls_recovery_counts(self.config)["tls_failures"], 0)
        self.assertEqual(web.tls_recovery_counts(self.config)["direct"]["pending"], 1)
        task["aria2_tls_failures"].update(task.pop("aria2_tracking"))
        new["failed"] = True
        self.assertEqual([r["state"] for r in detail(8)], ["pending", "failed"])
        self.assertEqual(web.tls_recovery_counts(self.config)["tls_failures"], 1)
        self.assertEqual(web.tls_recovery_counts(self.config)["direct"]["failed"], 1)
        old.update(attempt_timeout=600, attempted_at=1)
        self.assertEqual(detail(9)[0]["state"], "attempted")
        task.pop("aria2_tls_failures")
        task["aria2_video_sizes"] = {"old": dict(old, confirmed=True),
                                      "new": dict(name=other, gid=direct, confirmed=True, transport="direct")}
        self.assertEqual([r["state"] for r in detail(9)], ["confirmed", "confirmed"])
        task["aria2_video_sizes"]["old"]["transport"] = "https"
        self.assertEqual(detail(9)[0]["state"], "recovered")
        self.assertEqual(original, self.web_manager.get(run_id))
        self.assertNotIn("direct", web.tls_recovery_counts(self.config))

    def test_results_reject_fuzzy_gid_cross_source_and_unrelated_config_data(self):
        gid, name = "1234567890abcdef", "示例.mp4"
        row = dict(name=name, gid=gid, cancelled=True)
        task = {"aria2_video_sizes": {"old": row, "other": dict(row, gid="3" * 16, name="private.mp4")}}
        self.config["tasklist"] = [task]
        web.Config.write_json(self.config_path, self.config)
        line = f"Aria2提交响应丢失，等待复核: /cartoon/{name}（GID: {gid}）"
        invalid = ["查询内容 " + line, line + "1", line.replace(gid, gid[-5:]), line.replace(gid, "z" * 16),
                   line.replace(name, "其他.mp4"), f"📥 HTTPS已排队: /cartoon/{name}（编号: {gid}）"]
        self.assertEqual(web.run_download_results([{"text": text} for text in invalid]), [])
        self.assertEqual(web.run_download_results([{"text": line}] * 2),
                         [dict(id=gid, name=name, direct=False, state="cancelled")])
        self.config["tasklist"].append(task)
        web.Config.write_json(self.config_path, self.config)
        self.assertEqual(web.run_download_results([{"text": line}]), [])
        with patch.object(web.Config, "read_json", side_effect=OSError("private")) as read:
            self.assertEqual(web.run_download_results([{"text": "普通日志"}]), [])
            read.assert_not_called()
            self.assertEqual(web.run_download_results([{"text": line}]), [])

    def test_original_link_run_passes_the_selected_task_and_records_its_mode(self):
        url = "https://pan.quark.cn/s/example#/list/share/folder"
        task = {"taskname": "指定作品", "shareurl": url}
        self.script.write_text(
            "import json, os\n"
            "print(os.environ.get('QAS_MANUAL_RUN'))\n"
            f"print(json.loads(os.environ['TASKLIST']) == {[task]!r})\n", encoding="utf-8")
        response = self.client.post("/api/runs", json={"source_mode": "original", "tasklist": [task]})
        self.assertEqual(response.status_code, 202)
        record = response.json["data"]
        self.assertEqual((record["trigger"], record["task"]), ("manual_original", task["taskname"]))
        finished = self.finish(self.web_manager, record["id"])
        self.assertEqual([line["text"] for line in finished["logs"]], ["original", "True"])
        self.assertEqual(self.client.get(f"/api/runs/{record['id']}").json["data"]["trigger"], "manual_original")

    def test_manual_api_queues_other_tasks_deduplicates_both_modes_and_advances_on_failure(self):
        tasks = [dict(taskname=f"任务{n}", shareurl=f"https://pan.quark.cn/s/test-{n}") for n in range(3)]
        self.config["tasklist"] = tasks
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.script.write_text(
            "import json,os,sys,time\nfrom pathlib import Path\n"
            "task, = json.loads(os.environ['TASKLIST'])\n"
            "print('QAS_PROGRESS: '+json.dumps({'stage':'signin','task':'检查账号'}), flush=True)\n"
            "print(task['taskname'], os.environ['QAS_MANUAL_RUN'])\n"
            "if task['taskname'] == '任务0':\n"
            "    until = time.monotonic() + 4\n"
            "    while not Path(sys.argv[1]).with_name('release').exists() and time.monotonic() < until: time.sleep(.01)\n"
            "    raise SystemExit(3)\n", encoding="utf-8")

        def submit(index, original=False):
            payload = {"tasklist": [tasks[index]], "require_saved": True}
            if original:
                payload["source_mode"] = "original"
            response = self.client.post("/api/runs", json=payload)
            self.assertEqual(response.status_code, 202)
            return response.json["data"]

        manager = self.web_manager
        first = submit(0)
        try:
            with manager.condition:
                self.assertTrue(manager.condition.wait_for(lambda: manager.get(first["id"])["stage"] == "signin", 3))
            second = submit(1, original=True)
            self.assertEqual((second["task_index"], second["status"]), (1, "queued"))
            with patch("run_manager.MAX_QUEUED", 2):
                duplicate = submit(0, original=True)
                self.assertEqual((duplicate["id"], duplicate["trigger"], duplicate["task_name"], duplicate["status"]),
                                 (first["id"], "manual", "任务0", "running"))
                self.assertEqual(submit(1)["id"], second["id"])
                self.assertEqual(self.client.post("/api/runs", json={"tasklist": [tasks[2]]}).status_code, 400)
            for body in ({}, {"quark_test": True}, {"tasklist": tasks}):
                self.assertEqual(self.client.post("/api/runs", json=body).status_code, 409)
            for trigger in ("downloads", "scheduled"):
                self.assertFalse(manager.start({}, trigger=trigger)[0])
            self.assertEqual(len(manager.list()), 2)
        finally:
            (self.root / "release").touch()
        failed = self.finish(manager, first["id"])
        completed = self.finish(manager, second["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(completed["status"], "succeeded")
        self.assertGreaterEqual(completed["started_at"], failed["finished_at"])
        self.assertEqual(completed["logs"][0]["text"], "任务1 original")
        again = submit(1)
        self.assertNotEqual(again["id"], second["id"])
        self.assertEqual(self.finish(manager, again["id"])["logs"][0]["text"], "任务1 1")

    def test_require_saved_rejects_stale_click_but_allows_manual_edits_on_the_same_task(self):
        task = {"taskname": "作品", "shareurl": "https://pan.quark.cn/s/first", "savepath": "/first"}
        request = {"tasklist": [dict(task, pattern="edited")], "require_saved": True}
        for saved in ([], [dict(task, shareurl="replacement")], [dict(task, savepath="/moved")]):
            self.config["tasklist"] = saved
            self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
            for mode in ({}, {"source_mode": "original"}):
                result = self.client.post("/api/runs", json={**request, **mode})
                self.assertEqual(result.status_code, 400)
                self.assertIn("刷新页面", result.json["message"])
        manager = self.web_manager
        self.assertEqual(manager.list(), [])
        self.config["tasklist"] = [task]
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        with patch.object(manager, "_execute", wraps=manager._execute) as execute:
            response = self.client.post("/api/runs", json=request)
            self.assertEqual(response.status_code, 202)
            run = response.json["data"]
            self.assertEqual(self.finish(manager, run["id"])["status"], "succeeded")
            self.assertEqual(execute.call_args.args[1], {"tasklist": request["tasklist"]})

    def test_require_saved_only_accepts_true_for_an_individual_manual_task(self):
        task = {"taskname": "作品", "shareurl": "https://pan.quark.cn/s/first"}
        request = {"tasklist": [task], "require_saved": True}
        self.config["tasklist"] = [task]
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        for changes in ({"tasklist": []}, {"tasklist": [task, task]}, {"quark_test": True},
                        {"cookie": []}, {"push_config": {}}, {"require_saved": False},
                        {"require_saved": 1}, {"require_saved": "true"}, {"require_saved": None}):
            with self.subTest(changes=changes):
                self.assertEqual(self.client.post("/api/runs", json={**request, **changes}).status_code, 400)
        discovery = {"discovery_id": "anime:1", "require_saved": True}
        self.assertEqual(self.client.post("/api/runs", json=discovery).status_code, 400)
        for trigger in ("scheduled", "downloads", "discovery", "https_recovery"):
            with self.assertRaises(ValueError):
                self.web_manager.start(request, trigger=trigger)
        self.assertEqual(self.web_manager.list(), [])

    def test_original_link_rejects_ambiguous_runs_before_starting_a_process(self):
        task = {"taskname": "指定作品", "shareurl": "https://pan.quark.cn/s/example"}
        for changes in ({}, {"tasklist": [task, task]}, {"tasklist": [{"taskname": "缺链接"}]},
                        {"tasklist": [task], "quark_test": True}, {"discovery_id": "anime:1"},
                        {"tasklist": [task], "source_mode": "invalid"}):
            with self.subTest(changes=changes):
                result = self.client.post("/api/runs", json={"source_mode": "original", **changes})
                self.assertEqual(result.status_code, 400)
        self.assertEqual(self.web_manager.list(), [])

    def test_retention_settings_validate_and_persist_without_touching_tasks(self):
        with patch.object(web, "reload_tasks", return_value=True):
            for value in (0, 366, True, "7", 1.5, None):
                response = self.client.post("/update", json={"run_history": {"retention_days": value}})
                self.assertEqual(response.status_code, 400)
            self.assertEqual(self.client.post("/update", json={"run_history": []}).status_code, 400)
            response = self.client.post("/update", json={"run_history": {"retention_days": 30}})
        self.assertTrue(response.json["success"])
        saved = web.Config.read_json(self.config_path)
        self.assertEqual(saved["run_history"]["retention_days"], 30)
        self.assertEqual(saved["tasklist"], self.config["tasklist"])
        self.assertEqual(saved["cookie"], self.config["cookie"])

    def test_api_returns_immediately_and_schedule_uses_same_history(self):
        self.script.write_text("import time\nprint('live', flush=True)\ntime.sleep(0.4)\nprint('end')\n", encoding="utf-8")
        response = self.client.post("/api/runs", json={"tasklist": [{"taskname": "测试作品"}]})
        self.assertEqual(response.status_code, 202)
        run_id = response.json["data"]["id"]
        self.assertEqual(self.client.post("/api/runs", json={}).status_code, 409)
        self.assertEqual(web.run_python([])["id"], run_id)
        self.assertEqual(self.client.get("/api/runs").json["data"][0]["id"], run_id)
        result = self.finish(self.web_manager, run_id)
        self.assertEqual(result["task"], "测试作品")
        self.assertEqual(self.client.get(f"/api/runs/{run_id}?after={result['cursor']}").json["data"]["logs"], [])
        scheduled = web.run_python([])
        self.assertEqual(self.finish(self.web_manager, scheduled["id"])["trigger"], "scheduled")

    def test_sse_client_disconnect_does_not_cancel_run(self):
        self.script.write_text("import time\nprint('first', flush=True)\ntime.sleep(0.2)\nprint('last')\n", encoding="utf-8")
        response = self.client.post("/run_script_now", json={}, buffered=False)
        run_id = response.headers["X-Run-ID"]
        self.assertIn(b"first", next(iter(response.response)))
        response.close()
        result = self.finish(self.web_manager, run_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertIn("last", [line["text"] for line in result["logs"]])

    def test_discovery_request_is_queued_without_fetching_calendar_in_request(self):
        with patch.object(self.web_manager, "start", return_value=(True, {"id": "a" * 32, "discovery_id": "bangumi:42"})) as start, \
                patch.object(web, "get_calendar") as calendar:
            response = self.client.post("/api/runs", json={"discovery_id": "bangumi:42"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["data"]["discovery_id"], "bangumi:42")
        calendar.assert_not_called()
        start.assert_called_once_with({"discovery_id": "bangumi:42"}, trigger="discovery")

    def test_actual_discovery_subprocess_reports_missing_cookie_without_network(self):
        self.config["cookie"] = []
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        response = self.client.post("/api/runs", json={"discovery_id": "bangumi:42"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["data"]["trigger"], "discovery")
        result = self.finish(self.web_manager, response.json["data"]["id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(any("Cookie" in line["text"] for line in result["logs"]))


class DiscoveryWorkerTests(RunFixture):
    def setUp(self):
        super().setUp()
        self.config["discovery"] = {"savepath": "/cartoon", "auto_download": False}
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        from scripts import subscribe_and_run
        self.worker = subscribe_and_run
        self.calendar = {"days": [{"anime": [{"id": "bangumi:42", "title": "测试作品", "search_title": "测试作品", "year": 2026}]}]}
        for owner, name, value in ((web, "CONFIG_PATH", str(self.config_path)), (web, "config_data", self.config),
                                   (web, "task_plugins_config_default", {})):
            patcher = patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, result, missing_cookie=False):
        if missing_cookie:
            self.config["cookie"] = []
            self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        output = io.StringIO()
        with patch.object(self.worker.sys, "argv", ["subscribe_and_run.py", str(self.config_path)]), \
                patch.dict(os.environ, {"QAS_RUN_PAYLOAD": json.dumps({"discovery_id": "bangumi:42"}), "QAS_RUN_PROGRESS": "0"}), \
                patch.object(web, "get_calendar", return_value=self.calendar), \
                patch.object(web, "get_search_aliases", return_value=[]), \
                patch.object(web.Config, "load_plugins", return_value=({}, {}, {})), \
                patch.object(web.Quark, "find_valid_resource", return_value=result) as find, \
                patch.object(self.worker.qas, "main") as run, contextlib.redirect_stdout(output):
            code = self.worker.main()
            tasks = json.loads(os.environ.get("TASKLIST", "[]"))
        return code, tasks, run, find, output.getvalue()

    def test_worker_creates_one_subscription_then_runs_it_without_schedule_filter(self):
        result = {"success": True, "candidate": {"shareurl": "https://pan.quark.cn/s/example"}}
        code, tasks, run, find, _ = self.execute(result)
        self.assertEqual(code, 0)
        run.assert_called_once()
        find.assert_called_once()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["resource_id"], "bangumi:42")
        self.assertNotIn("runweek", tasks[0])
        stored = json.loads(self.config_path.read_text(encoding="utf-8"))["tasklist"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["runweek"], list(range(1, 8)))
        code, tasks, run, find, _ = self.execute(result)
        self.assertEqual(code, 0)
        run.assert_called_once()
        find.assert_not_called()
        self.assertEqual(len(json.loads(self.config_path.read_text(encoding="utf-8"))["tasklist"]), 1)

    def test_search_failure_and_missing_cookie_are_nonzero_without_starting_transfer(self):
        failure = {"success": False, "error": "查询暂未完成", "source_errors": [{"source": "Google", "message": "需要人工验证"}],
                   "queries": ["测试作品 02"]}
        code, tasks, run, _, output = self.execute(failure)
        self.assertEqual(code, 75)
        self.assertEqual(tasks, [])
        run.assert_not_called()
        self.assertIn("Google", output)
        self.assertIn("需要人工验证", output)
        code, _, run, find, output = self.execute(failure, missing_cookie=True)
        self.assertEqual(code, 1)
        run.assert_not_called()
        find.assert_not_called()
        self.assertIn("Cookie", output)


if __name__ == "__main__":
    unittest.main()
