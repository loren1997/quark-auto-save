import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import quark_auto_save as runner
from quark_auto_save import Config


def task(name="作品", url="https://pan.quark.cn/s/old"):
    return {"taskname": name, "shareurl": url, "savepath": "/订阅/" + name,
            "startfid": "old-episode", "addition": {"media": {"enabled": True}}}


def increment_worker(path, iterations):
    print("ready", flush=True)
    sys.stdin.readline()
    for _ in range(iterations):
        with Config.locked(path):
            current = Config.read_json(path)
            current["count"] += 1
            current["payload"] = str(current["count"]) * 8000
            time.sleep(0.002)
            Config.write_json(path, current)


class ConfigPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config.json"

    def test_nested_lock_and_atomic_serialization_failure(self):
        original = {"tasklist": [task()], "label": "保持完整"}
        with Config.locked(self.path):
            with Config.locked(str(self.path)):
                Config.write_json(self.path, original)
                self.assertEqual(Config.read_json(self.path), original)

        def interrupted_dump(data, stream, **kwargs):
            stream.write('{"partial":')
            raise TypeError("unserializable")

        with patch.object(runner.json, "dump", side_effect=interrupted_dump):
            with self.assertRaisesRegex(TypeError, "unserializable"):
                Config.write_json(self.path, {"new": True})
        self.assertEqual(Config.read_json(self.path), original)
        self.assertEqual(list(self.path.parent.glob(".quark-config-*.tmp")), [])

    def test_failed_replace_retains_original_and_reports_error(self):
        Config.write_json(self.path, {"before": True})
        with patch.object(runner.os, "replace", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                Config.write_json(self.path, {"after": True})
        self.assertEqual(Config.read_json(self.path), {"before": True})
        self.assertEqual(list(self.path.parent.glob(".quark-config-*.tmp")), [])

    def test_two_process_updates_and_complete_reads(self):
        Config.write_json(self.path, {"count": 0, "payload": "0" * 8000})
        workers = []
        try:
            for _ in range(2):
                worker = subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), "worker", str(self.path), "15"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                workers.append(worker)
            for worker in workers:
                self.assertEqual(worker.stdout.readline().strip(), "ready")
            for worker in workers:
                worker.stdin.write("start\n")
                worker.stdin.flush()
            reads = 0
            deadline = time.monotonic() + 20
            while any(worker.poll() is None for worker in workers):
                self.assertLess(time.monotonic(), deadline, "configuration workers stalled")
                snapshot = Config.read_json(self.path)
                self.assertEqual(snapshot["payload"], str(snapshot["count"]) * 8000)
                reads += 1
                time.sleep(0.005)
            for worker in workers:
                _, errors = worker.communicate(timeout=5)
                self.assertEqual(worker.returncode, 0, errors)
            self.assertGreater(reads, 0)
            self.assertEqual(Config.read_json(self.path)["count"], 30)
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=5)

    def test_merge_preserves_new_deleted_reordered_and_edited_tasks(self):
        original = {"tasklist": [task("A"), task("B"), task("C")], "source": {"server": "old"}}
        updated = deepcopy(original)
        updated["tasklist"][0]["shareurl_ban"] = "分享失效"
        updated["tasklist"][1]["shareurl_ban"] = "分享失效"
        current = {"tasklist": [deepcopy(original["tasklist"][2]), task("new"), deepcopy(original["tasklist"][0])],
                   "source": {"server": "user-selected"}}
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual([item["taskname"] for item in current["tasklist"]], ["C", "new", "A"])
        self.assertEqual(current["tasklist"][-1]["shareurl_ban"], "分享失效")
        self.assertEqual(current["source"]["server"], "user-selected")

    def test_verified_aliases_persist_without_overwriting_user_edit(self):
        original = {"tasklist": [task()]}
        updated = deepcopy(original)
        updated["tasklist"][0]["search_aliases"] = ["官方译名"]
        current = deepcopy(original)
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["tasklist"][0]["search_aliases"], ["官方译名"])
        current["tasklist"][0]["search_aliases"] = ["用户别名"]
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["tasklist"][0]["search_aliases"], ["用户别名"])

    def test_task_identity_changes_are_not_overwritten(self):
        for field, value in (("taskname", "重命名"), ("shareurl", "https://pan.quark.cn/s/user"), ("savepath", "/new")):
            with self.subTest(field=field):
                original = {"tasklist": [task()]}
                updated = deepcopy(original)
                updated["tasklist"][0]["shareurl_ban"] = "expired"
                current = deepcopy(original)
                current["tasklist"][0][field] = value
                expected = deepcopy(current)
                Config.merge_runtime_state(current, original, updated)
                self.assertEqual(current, expected)

    def test_manual_switch_keeps_tracking_for_copied_subscription_after_reorder(self):
        first = dict(task("我们生活在南京 (2026)"), resource_id="tv:42", savepath="/cartoon",
                     aria2_tracking={"before": {"gid": "keep"}})
        second = dict(task("梦响年代 (2026)"), resource_id="tv:42", savepath="/cartoon", runweek=[4])
        initial = {"tasklist": [first, second], "cookie": "fixture", "download_defaults_version": 1}
        Config.write_json(self.path, initial)
        submitted = {str(i): {"gid": f"{i:016x}", "partial": True} for i in range(1, 4)}

        def switch(account, tasks, *, latest):
            self.assertTrue(latest)
            self.assertNotIn("aria2_tracking", tasks[0])
            tasks[0].update(shareurl="https://pan.quark.cn/s/new", aria2_tracking=submitted)
            current = Config.read_json(self.path)
            current["tasklist"].reverse()
            current["tasklist"][0]["replace"] = "用户的新规则"
            Config.write_json(self.path, current)

        request = {key: value for key, value in second.items() if key != "runweek"}
        with patch.object(sys, "argv", ["quark_auto_save.py", str(self.path)]), \
                patch.dict(os.environ, {"TASKLIST": json.dumps([request]), "QAS_MANUAL_RUN": "1"}, clear=True), \
                patch.object(runner, "CONFIG_DATA", {}), patch.object(runner, "NOTIFYS", []), \
                patch.object(runner, "Quark"), patch.object(runner, "verify_account"), \
                patch.object(runner, "do_save", side_effect=switch), patch("builtins.print") as output:
            runner.main()
        saved, other = Config.read_json(self.path)["tasklist"]
        self.assertEqual(saved["shareurl"], "https://pan.quark.cn/s/new")
        self.assertEqual(saved["aria2_tracking"], submitted)
        self.assertEqual(saved["replace"], "用户的新规则")
        self.assertEqual(saved["runweek"], [4])
        self.assertEqual((other["shareurl"], other["aria2_tracking"]), (first["shareurl"], first["aria2_tracking"]))
        self.assertNotIn("跟踪记录保存失败", str(output.call_args_list))

    def test_duplicate_resource_switch_requires_unique_title_path_and_unchanged_identity(self):
        a = dict(task("甲"), resource_id="tv:42", savepath="/cartoon")
        b = dict(task("乙"), resource_id="tv:42", savepath="/cartoon")
        for conflict in ("original", "updated", "current", "new_resource", "edited_link"):
            with self.subTest(conflict=conflict):
                original = {"tasklist": [deepcopy(a), deepcopy(b)]}
                updated, current = deepcopy(original), deepcopy(original)
                updated["tasklist"][1].update(shareurl="changed", aria2_tracking={"fid": {"gid": "test"}})
                if conflict == "new_resource":
                    current["tasklist"][1]["resource_id"] = "tv:88"
                elif conflict == "edited_link":
                    current["tasklist"][1]["shareurl"] = "user-edited"
                else:
                    group = {"original": original, "updated": updated, "current": current}[conflict]
                    group["tasklist"].append(dict(b, shareurl="another"))
                expected = deepcopy(current)
                Config.merge_runtime_state(current, original, updated)
                self.assertEqual(current, expected)

    def test_unsaved_identity_cannot_claim_tracking_and_logs_missing_new_submissions(self):
        saved = dict(task(), resource_id="tv:42", aria2_tracking={"old": {"gid": "keep"}})
        initial = {"tasklist": [saved], "cookie": "fixture", "download_defaults_version": 1}
        Config.write_json(self.path, initial)
        temporary = dict(saved, resource_id="other", aria2_tracking={"fake": {"gid": "from-ui"}})

        def submit(account, tasks, *, latest):
            self.assertNotIn("aria2_tracking", tasks[0])
            tasks[0].update(shareurl="switched", aria2_tracking={"new": {"gid": "test"}})

        with patch.object(sys, "argv", ["quark_auto_save.py", str(self.path)]), \
                patch.dict(os.environ, {"TASKLIST": json.dumps([temporary]), "QAS_MANUAL_RUN": "1"}, clear=True), \
                patch.object(runner, "CONFIG_DATA", {}), patch.object(runner, "NOTIFYS", []), \
                patch.object(runner, "Quark"), patch.object(runner, "verify_account"), \
                patch.object(runner, "do_save", side_effect=submit), patch("builtins.print") as output:
            runner.main()
        current = Config.read_json(self.path)["tasklist"][0]
        self.assertEqual(current["shareurl"], saved["shareurl"])
        self.assertEqual(current["aria2_tracking"], saved["aria2_tracking"])
        self.assertIn("1 个新下载的跟踪记录保存失败", str(output.call_args_list))

    def test_client_cannot_inject_or_erase_transfer_receipts_and_cleanup(self):
        task = {"taskname": "测试", "shareurl": "one", "savepath": "/cartoon"}
        new = dict(task, aria2_tracking={"fid": {"gid": "real"}}, upgrade_cleanup={"123": "owned"},
                   upgrade_pending={"owned": "456"})
        current = {"tasklist": [task.copy()]}
        Config.merge_task_state(current, task, new)
        forged = dict(task, upgrade_cleanup={"456": "untrusted"}, aria2_pending_upgrades={"gid": "fake"})
        other = dict(forged, shareurl="other")
        Config.restore_transfer_state([forged, other], current["tasklist"])
        self.assertEqual(forged, new)
        self.assertEqual(other, dict(task, shareurl="other"))
        Config.merge_task_state(current, new, task)
        self.assertEqual(current["tasklist"], [task])

    def test_rename_retry_state_survives_runtime_merge_and_clears_on_success(self):
        original = {"tasklist": [task()]}
        updated = deepcopy(original)
        retry = {"saved-id": {"original": "01.mp4", "renamed": "测试剧 S01E01.mp4", "path": "/cartoon"}}
        updated["tasklist"][0]["rename_pending"] = retry
        current = deepcopy(original)
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["tasklist"][0]["rename_pending"], retry)
        Config.merge_runtime_state(current, updated, original)
        self.assertNotIn("rename_pending", current["tasklist"][0])

    def test_new_season_keeps_submitted_downloads_but_not_old_jobs_or_injected_state(self):
        saved = dict(task("异兽魔都 (2020)"), resource_id="bangumi:42", replace="{TASKNAME}.S01E{E}.{EXT}")
        active = {"gid": "a" * 16, "fid": "video", "name": "S01E01.mkv", "size": 300, "partial": True}
        previous = {"gid": "b" * 16, "name": "S01E02.mkv", "size": 100}
        direct = dict(active, gid="c" * 16, fid="direct", name=previous["name"], previous=previous,
                      host="old.drive.quark.cn", origin="direct", md5="a" * 32, checkpoint={"offset": 100})
        recovery = dict(active, gid="d" * 16, fid="tls", name="S01E03.mkv", retry_after=100)
        stage = dict(active, gid="e" * 16, fid="stage", stage=".qas-stage.part")
        saved.update(aria2_tracking={"video": active, "cancelled": dict(active, cancelled=True)},
                     aria2_pending_upgrades={"larger": stage},
                     aria2_video_sizes={"direct": dict(previous, confirmed=True), "stopped": {"cancelled": True},
                                        "stale": {"gid": "f" * 16}},
                     aria2_tls_failures={"direct": direct, "recovery": recovery,
                                         "blocked": dict(active, fid="pending"), "failed": dict(active, failed=True),
                                         "cancelled": dict(active, cancelled=True)},
                     aria2_pending={"pending": "/cartoon/old.mkv"}, aria2_pending_dirs={"folder": "old"},
                     rename_pending={"old": {}}, upgrade_pending={"old": {}}, upgrade_cleanup={"old": "old"},
                     repair_history=[{"old": True}], shareurl_ban="expired")
        edited = dict(saved, shareurl="https://pan.quark.cn/s/new", replace="{TASKNAME}.S02E{E}.{EXT}",
                      aria2_tracking={"forged": {"gid": "client"}}, aria2_tls_failures={"fake": recovery})
        with patch.dict(os.environ, {"QAS_HTTPS_DIRECT_HOSTS": direct["host"]}):
            Config.restore_transfer_state([edited], [saved])
        self.assertEqual(edited["replace"], "{TASKNAME}.S02E{E}.{EXT}")
        self.assertEqual(edited["aria2_tracking"], {"video": active})
        self.assertEqual(edited["aria2_pending_upgrades"], {"larger": stage})
        self.assertEqual(edited["aria2_tls_failures"], {"direct": direct, "recovery": recovery})
        self.assertEqual(set(edited["aria2_video_sizes"]), {"direct", "stopped"})
        for key in ("aria2_pending", "aria2_pending_dirs", "rename_pending", "upgrade_pending",
                    "upgrade_cleanup", "startfid", "repair_history", "shareurl_ban"):
            self.assertNotIn(key, edited)
        edited["aria2_tls_failures"]["direct"]["checkpoint"]["offset"] = 200
        self.assertEqual(direct["checkpoint"]["offset"], 100)
        # A later execution reads the saved new identity and its still-running previous season.
        manual = dict(edited, aria2_tracking={})
        Config.restore_transfer_state([manual], [edited], allow_source_change=False)
        self.assertEqual(manual["aria2_tracking"], {"video": active})

    def test_new_share_requires_unique_same_task_and_download_location(self):
        saved = dict(task(), aria2_tracking={"original": {"gid": "real"}})
        other = dict(saved, shareurl="https://pan.quark.cn/s/other")
        replacement = dict(saved, shareurl="https://pan.quark.cn/s/new",
                           aria2_tracking={"forged": {"gid": "client"}}, rename_pending={"forged": {}})
        for reason in ("old_duplicate", "copy", "other_id", "other_path", "other_name",
                       "other_download_dir", "empty_share", "temporary"):
            with self.subTest(reason=reason):
                old, updated = [saved], [deepcopy(replacement)]
                if reason == "old_duplicate":
                    old.append(other)
                elif reason == "copy":
                    updated.append(dict(saved))
                elif reason == "other_id":
                    updated[0]["resource_id"] = "other"
                elif reason == "other_name":
                    updated[0]["taskname"] = "复制任务"
                elif reason == "other_path":
                    updated[0]["savepath"] = "/other"
                elif reason == "other_download_dir":
                    updated[0]["addition"]["aria2"] = {"save_path": "new"}
                elif reason == "empty_share":
                    updated[0]["shareurl"] = ""
                Config.restore_transfer_state(updated, old, allow_source_change=reason != "temporary")
                self.assertNotIn("aria2_tracking", updated[0])
                self.assertNotIn("rename_pending", updated[0])
                if reason == "copy":
                    self.assertEqual(updated[1]["aria2_tracking"], saved["aria2_tracking"])
        edited = dict(replacement, startfid="new-start")
        Config.restore_transfer_state([edited], [saved])
        self.assertEqual(edited["aria2_tracking"], saved["aria2_tracking"])
        self.assertEqual(edited["startfid"], "new-start")

    def test_first_season_submission_finishing_after_second_season_save(self):
        task1 = dict(task("异兽魔都 (2020)"), replace="{TASKNAME}.S01E{E}.{EXT}",
                     aria2_tracking={"old": {"gid": "unchanged"}})
        initial = {"tasklist": [task1], "cookie": "fixture", "download_defaults_version": 1,
                   "plugins": {"aria2": {"dir": "/downloads", "host_port": "local:6800"}}}
        Config.write_json(self.path, initial)
        receipt = {"gid": "a" * 16, "fid": "video", "name": "S01E12.mkv", "size": 300, "partial": True}

        def finish(account, tasks, *, latest):
            current = Config.read_json(self.path)
            edited = dict(task1, shareurl="season-two", replace="{TASKNAME}.S02E{E}.{EXT}", runweek=[2])
            Config.restore_transfer_state([edited], current["tasklist"])
            current["tasklist"] = [task("其他任务"), edited]
            edited["aria2_tracking"]["conflict"] = {"gid": "concurrent"}
            edited["aria2_video_sizes"] = {"cancelled": {"gid": "cancelled", "cancelled": True}}
            del edited["aria2_tracking"]["old"]
            Config.write_json(self.path, current)
            tasks[0].update(shareurl="auto-switched", aria2_pending={"old": "old.mp4"},
                            aria2_tracking={"old": {"gid": "unchanged"}, "video": receipt,
                                            "conflict": {"gid": "runtime", "partial": True},
                                            "cancelled": {"gid": "cancelled"}},
                            aria2_tls_failures={"tls": dict(receipt, gid="b" * 16, fid="tls")})

        with patch.object(sys, "argv", ["quark_auto_save.py", str(self.path)]), \
                patch.dict(os.environ, {"TASKLIST": json.dumps([task1]), "QAS_MANUAL_RUN": "1"}, clear=True), \
                patch.object(runner, "CONFIG_DATA", {}), patch.object(runner, "NOTIFYS", []), \
                patch.object(runner, "Quark"), patch.object(runner, "verify_account"), \
                patch.object(runner, "do_save", side_effect=finish), patch("builtins.print"):
            runner.main()
        other, saved = Config.read_json(self.path)["tasklist"]
        self.assertEqual(other, task("其他任务"))
        self.assertEqual((saved["shareurl"], saved["replace"], saved["runweek"]),
                         ("season-two", "{TASKNAME}.S02E{E}.{EXT}", [2]))
        self.assertNotIn("aria2_pending", saved)
        self.assertEqual(saved["aria2_tracking"], {"video": receipt, "conflict": {"gid": "concurrent"}})
        self.assertEqual(saved["aria2_tls_failures"]["tls"]["gid"], "b" * 16)
        self.assertTrue(saved["aria2_video_sizes"]["cancelled"]["cancelled"])

    def test_late_submission_does_not_follow_changed_environment_or_ambiguous_task(self):
        initial = {"tasklist": [task()], "cookie": "fixture", "plugins": {"aria2": {"dir": "/downloads"}}}
        updated = deepcopy(initial)
        updated["tasklist"][0]["aria2_tracking"] = {"video": {"gid": "test"}}
        for changed in ("account", "aria2", "directory", "duplicate", "resource_id"):
            with self.subTest(changed=changed):
                current = deepcopy(initial)
                edited = current["tasklist"][0]
                edited["shareurl"] = "season-two"
                if changed == "account":
                    current["cookie"] = "other"
                elif changed == "aria2":
                    current["plugins"]["aria2"]["dir"] = "/different"
                elif changed == "directory":
                    edited["addition"]["aria2"] = {"save_path": "other"}
                elif changed == "duplicate":
                    current["tasklist"].append(dict(edited, shareurl="duplicate"))
                else:
                    edited["resource_id"] = "other"
                expected = deepcopy(current)
                Config.merge_runtime_state(current, initial, updated)
                self.assertEqual(current, expected)

    def test_new_season_keeps_only_resumable_retry_and_normalizes_default_folder(self):
        retry = {"path": "/cartoon/S01E01.mkv", "size": 300, "attempt": 1, "retry_after": 12,
                 "partial": True, "retry_stage": False, "retry_dir": "/downloads/cartoon"}
        saved = dict(task(), savepath="/cartoon", resource_id=None,
                     aria2_pending={"retry": retry, "old": retry["path"], "cancelled": dict(retry, cancelled=True),
                                    "stage": dict(retry, retry_stage=True), "incomplete": dict(retry, partial=False),
                                    "wrong": dict(retry, retry_dir="")})
        for path in (None, "", "cartoon", "/cartoon/"):
            edited = dict(saved, shareurl="season-two", resource_id="", addition={"aria2": {"save_path": path}})
            Config.restore_transfer_state([edited], [saved])
            self.assertEqual(edited["aria2_pending"], {"retry": retry})
        initial = {"cookie": ["fixture"], "plugins": {"aria2": {"dir": "/downloads"}}}
        for malformed in (12, {}, [12], None, "", [None]):
            invalid = dict(initial, cookie=malformed)
            self.assertFalse(Config.same_download_environment(initial, invalid))
            self.assertFalse(Config.same_download_environment(invalid, invalid))

    def test_followup_handoff_during_season_save_is_atomic(self):
        active = {"gid": "a" * 16, "fid": "video", "name": "S01E12.mkv", "size": 300, "partial": True}
        pending = {"path": "/cartoon/S01E12.mkv", "size": 300, "attempt": 1, "retry_after": 12,
                   "partial": True, "retry_stage": False, "retry_dir": "/downloads/cartoon"}
        source = dict(task(), savepath="/cartoon", aria2_tracking={"video": active}, replace="season-one")
        initial = {"tasklist": [source], "cookie": "fixture", "plugins": {"aria2": {"dir": "/downloads"}}}

        def finish(work, **kwargs):
            edited = dict(source, shareurl="new", replace="season-two")
            Config.restore_transfer_state([edited], [source])
            if concurrent:
                edited["aria2_tracking"]["video"]["publish_failures"] = 1
            Config.write_json(self.path, dict(initial, tasklist=[edited]))
            del work["aria2_tracking"]
            work[field] = {key: receipt}

        for field, key, receipt in (("aria2_video_sizes", "title", dict(active, confirmed=True)),
                                    ("aria2_tls_failures", "title", active),
                                    ("aria2_pending", "video", pending)):
            for concurrent in (True, False):
                with self.subTest(field=field, concurrent=concurrent), patch("plugins.aria2.Aria2") as aria2, \
                        patch.object(runner, "Quark"), patch.dict(os.environ, {}, clear=True):
                    Config.write_json(self.path, initial)
                    aria2.return_value.run.side_effect = finish
                    runner.check_downloads(self.path)
                    saved = Config.read_json(self.path)["tasklist"][0]
                    self.assertEqual((saved["shareurl"], saved["replace"]), ("new", "season-two"))
                    if concurrent:
                        self.assertEqual(saved["aria2_tracking"]["video"]["publish_failures"], 1)
                        self.assertNotIn(field, saved)
                    else:
                        self.assertNotIn("aria2_tracking", saved)
                        self.assertEqual(saved[field], {key: receipt})

    def test_repaired_link_persists_but_conflicting_episode_marker_does_not(self):
        original = {"tasklist": [task()]}
        updated = deepcopy(original)
        updated["tasklist"][0].update(shareurl="https://pan.quark.cn/s/new", repair_history=[{"old": "old"}])
        del updated["tasklist"][0]["startfid"]
        current = deepcopy(original)
        current["tasklist"][0]["startfid"] = "user-episode"
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["tasklist"][0]["shareurl"], "https://pan.quark.cn/s/new")
        self.assertEqual(current["tasklist"][0]["startfid"], "user-episode")
        self.assertEqual(current["tasklist"][0]["repair_history"], [{"old": "old"}])

    def test_plugin_state_merges_without_losing_concurrent_settings(self):
        original = {"tasklist": [task()], "plugins": {"media": {"server": "old", "token": "old-token"}}}
        updated = deepcopy(original)
        updated["plugins"]["media"]["token"] = "new-token"
        updated["tasklist"][0]["addition"]["media"]["id"] = "matched-id"
        current = deepcopy(original)
        current["plugins"]["media"]["server"] = "user-server"
        current["tasklist"][0]["addition"]["media"]["enabled"] = False
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["plugins"]["media"], {"server": "user-server", "token": "new-token"})
        self.assertEqual(current["tasklist"][0]["addition"]["media"], {"enabled": False, "id": "matched-id"})

    def test_runtime_defaults_do_not_replace_user_plugin_settings(self):
        original = {"tasklist": [task()]}
        updated = deepcopy(original)
        updated["plugins"] = {"media": {"server": "default", "token": "new-token"}}
        current = deepcopy(original)
        current["plugins"] = {"media": {"server": "user-server"}}
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current["plugins"]["media"], {"server": "user-server", "token": "new-token"})

    def test_ambiguous_or_removed_runtime_tasks_do_not_delete_or_modify_tasks(self):
        original = {"tasklist": [task(), task()]}
        current = deepcopy(original)
        updated = deepcopy(original)
        updated["tasklist"][0]["shareurl_ban"] = "expired"
        Config.merge_runtime_state(current, original, updated)
        self.assertEqual(current, original)
        Config.merge_runtime_state(current, original, {"tasklist": []})
        self.assertEqual(current, original)

    def test_main_merges_user_changes_made_during_network_work(self):
        initial = {"cookie": ["test-cookie"], "tasklist": [task()], "plugins": {"media": {"server": "old", "token": "old-token"}}}
        Config.write_json(self.path, initial)

        def concurrent_change(account, tasks, *, scheduled):
            self.assertTrue(scheduled)
            with Config.locked(self.path):
                user_config = Config.read_json(self.path)
                user_config["tasklist"].append(task("用户新订阅"))
                user_config["tasklist"][0]["startfid"] = "user-episode"
                user_config["plugins"]["media"]["server"] = "user-server"
                Config.write_json(self.path, user_config)
            tasks[0]["shareurl_ban"] = "分享失效"
            tasks[0].pop("startfid")
            runner.CONFIG_DATA["plugins"]["media"]["token"] = "new-token"

        with patch.object(sys, "argv", ["quark_auto_save.py", str(self.path)]), \
             patch.dict(os.environ, {"QUARK_TEST": "", "TASKLIST": "", "QUARK_COOKIE": ""}), \
             patch.object(runner, "CONFIG_DATA", {}), patch.object(runner, "NOTIFYS", []), \
             patch.object(runner, "Quark"), patch.object(runner, "verify_account"), \
             patch.object(runner, "do_sign"), patch.object(runner, "do_save", side_effect=concurrent_change), \
             patch("builtins.print"):
            runner.main()
        current = Config.read_json(self.path)
        self.assertEqual(len(current["tasklist"]), 2)
        self.assertEqual(current["tasklist"][0]["startfid"], "user-episode")
        self.assertEqual(current["tasklist"][0]["shareurl_ban"], "分享失效")
        self.assertEqual(current["plugins"]["media"], {"server": "user-server", "token": "new-token"})


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        increment_worker(sys.argv[2], int(sys.argv[3]))
    else:
        unittest.main()
