import contextlib
import copy
import hashlib
import io
import unittest
from unittest.mock import Mock, patch

import quark_auto_save as qas


def media(fid, name, size, *, folder=False):
    return {"fid": fid, "file_name": name, "size": size, "dir": folder, "share_fid_token": "dummy"}


class QuarkRequestTests(unittest.TestCase):
    def test_request_timeout_is_bounded_and_can_be_overridden(self):
        account = qas.Quark()
        with patch.object(qas.requests, "request") as send:
            account._send_request("GET", "https://example.invalid/")
            self.assertEqual(send.call_args.kwargs["timeout"], (5, 15))
            account._send_request("GET", "https://example.invalid/", timeout=3)
            self.assertEqual(send.call_args.kwargs["timeout"], 3)

    def test_query_task_stops_on_timeout_or_invalid_reply(self):
        account = qas.Quark()
        pending = {"status": 200, "code": 0, "data": {"status": 1}}
        with patch.object(account, "_send_request") as send, patch.object(qas.time, "sleep"):
            send.return_value.json.return_value = pending
            with patch.object(qas.time, "monotonic", side_effect=[0, 10, 121]):
                self.assertEqual(account.query_task("slow")["code"], 504)
            self.assertEqual(send.call_count, 2)
            for reply in ({"status": 500, "code": 1}, {"status": 200, "code": 0, "data": None}):
                send.return_value.json.return_value = reply
                self.assertNotIn(account.query_task("invalid")["code"], (0, 1))
            complete = {"status": 200, "code": 0, "data": {"status": 2}}
            send.return_value.json.side_effect = [pending, complete]
            self.assertEqual(account.query_task("done"), complete)

    def test_ls_dir_requires_complete_unique_listing_before_cleanup(self):
        account = qas.Quark()
        def page(fids, total):
            return Mock(json=Mock(return_value={"code": 0, "metadata": {"_total": total},
                                               "data": {"list": [{"fid": f} for f in fids]}}))
        for replies in ([page([], 1)], [page(["a"], 2), page(["a"], 2)], [page(["a"], 2), page([], 1)]):
            with patch.object(account, "_send_request", side_effect=replies):
                self.assertNotEqual(account.ls_dir("stage")["code"], 0)
        with patch.object(account, "_send_request", side_effect=[page(["a"], 2), page(["b"], 2)]):
            self.assertEqual(account.ls_dir("dest")["data"]["list"], [{"fid": "a"}, {"fid": "b"}])


class VideoSizeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.quark = qas.Quark()
        self.root = "/cartoon"
        self.quark.savepath_fid = {self.root: "dest"}
        self.task = {"taskname": "一斩苍穹(2026)", "shareurl": "https://pan.quark.cn/s/source",
                     "savepath": self.root, "pattern": qas.MEDIA_PATTERN, "replace": "{TASKNAME}.S01E{E}.{EXT}"}
        self.name = "一斩苍穹(2026).S01E21"
        self.small, self.big = 688095396, 2748779069
        self.sources = {"": [media("m", "21.mp4", self.small), media("k", "21.mkv", self.big)]}
        self.cloud, self.jobs, self.recycled = {"dest": []}, [], []
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(qas, "CONFIG_DATA", {}))
        self.enterContext(patch.object(self.quark, "get_stoken", return_value={"status": 200, "data": {"stoken": "s"}}))
        self.enterContext(patch.object(self.quark, "get_detail", side_effect=lambda _p, _s, fid, **_k: self.listing(self.sources[str(fid or "")])))
        self.enterContext(patch.object(self.quark, "ls_dir", side_effect=lambda fid: self.listing(self.cloud[fid])))
        self.enterContext(patch.object(self.quark, "save_file", side_effect=self.save))
        self.enterContext(patch.object(self.quark, "query_task", side_effect=lambda n: {
            "code": 0, "data": {"save_as": {"save_as_top_fids": self.jobs[n]}}}))
        self.enterContext(patch.object(self.quark, "mkdir", side_effect=self.mkdir))
        self.enterContext(patch.object(self.quark, "rename", side_effect=self.rename))
        self.enterContext(patch.object(self.quark, "move_files", side_effect=self.move))
        self.enterContext(patch.object(self.quark, "delete", side_effect=self.delete))

    def listing(self, items):
        return {"code": 0, "data": {"list": copy.deepcopy(items)}}

    def save(self, fids, _tokens, dest, *_):
        sources = {f["fid"]: f for items in self.sources.values() for f in items}
        saved = []
        for fid in fids:
            source = sources[fid]
            self.assertFalse(any(f["file_name"] == source["file_name"] for f in self.cloud[dest]))
            saved.append("saved-" + fid)
            self.cloud[dest].append(dict(source, fid=saved[-1]))
        self.jobs.append(saved)
        return {"code": 0, "data": {"task_id": len(self.jobs) - 1}}

    def mkdir(self, path):
        self.assertNotIn("stage", self.cloud)
        self.cloud["stage"] = []
        self.cloud["dest"].append(media("stage", path.rsplit("/", 1)[-1], None, folder=True))
        return {"code": 0, "data": {"fid": "stage"}}

    def locate(self, fid):
        return next((files, f) for files in self.cloud.values() for f in files if f["fid"] == fid)

    def rename(self, fid, name):
        files, target = self.locate(fid)
        self.assertFalse(any(f["file_name"] == name for f in files if f["fid"] != fid))
        target["file_name"] = name
        return {"code": 0}

    def move(self, fids, dest):
        for fid in fids:
            files, target = self.locate(fid)
            self.assertFalse(any(f["file_name"] == target["file_name"] for f in self.cloud[dest]))
            self.cloud[dest].append(target)
            files.remove(target)
        return {"code": 0}

    def delete(self, fids):
        for fid in fids:
            files, target = self.locate(fid)
            if target.get("dir"):
                self.assertEqual(self.cloud.pop(fid), [])
            files.remove(target)
            self.recycled.append(fid)
        return {"code": 0}

    def test_across_folders_choose_largest_after_renaming_and_keep_subtitles(self):
        small, big = self.sources[""]
        self.sources = {"": [media("a", "A", None, folder=True), media("b", "B", None, folder=True)],
                        "a": [small, media("s", "21.srt", 100)], "b": [big]}
        tree = self.quark.do_save_task(self.task)
        self.assertCountEqual(self.jobs[0], ["saved-k", "saved-s"])
        self.assertCountEqual([f["file_name"] for f in self.cloud["dest"]], [self.name + ".srt", self.name + ".mkv"])
        self.assertEqual(tree.get_node("saved-k").data["size"], self.big)
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(len(self.jobs), 1)

    def test_upgrade_only_smaller_video_leave_other_episodes_and_subtitles(self):
        self.task["aria2_pending"] = {"old": "/old", "unrelated": "/keep"}
        self.task["aria2_tracking"] = {"old": {"gid": "g1"}, "unrelated": {"gid": "g2"}}
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small), media("sub", self.name + ".ass", 123),
                              media("other", self.name + "0.mkv", 123)]
        tree = self.quark.do_save_task(self.task)
        self.assertCountEqual(self.recycled, ["old", "stage"])
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertEqual(tree.get_node("saved-k").data["replaced_video_names"], [self.name + ".mp4"])
        self.assertEqual(self.task["aria2_pending"], {"unrelated": "/keep"})
        self.assertEqual(self.task["aria2_tracking"], {"unrelated": {"gid": "g2"}})
        self.assertCountEqual([f["fid"] for f in self.cloud["dest"]], ["saved-k", "other", "sub"])
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(len(self.jobs), 1)

    def test_equal_smaller_or_unknown_size_keeps_the_existing_file(self):
        for new, existing in [(self.small, self.big), (self.big, self.big), (None, self.big),
                              ("invalid", self.big), (self.big, None)]:
            with self.subTest(new=new, existing=existing):
                self.cloud["dest"] = [media("old", self.name + ".mp4", existing)]
                self.sources[""] = [media("k", "21.mkv", new)]
                self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, [])
        self.assertEqual(self.jobs, [])

    def test_same_exact_filename_preserves_old_copy_on_move_failure_then_resumes(self):
        filename = self.name + ".mkv"
        self.cloud["dest"] = [media("old", filename, self.small)]
        self.sources[""] = [media("k", filename, self.big)]
        with patch.object(self.quark, "move_files", return_value={"code": 400}):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.locate("old")[1]["file_name"], filename)
        self.assertEqual(self.recycled, [])
        tree = self.quark.do_save_task(self.task)
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertEqual(tree.get_node("saved-k").data["replaced_video_names"], [filename])
        self.assertEqual([f["file_name"] for f in self.cloud["dest"]], [filename])

    def test_wrong_staged_size_cannot_replace_an_existing_video(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        def wrong_size(*args):
            response = self.save(*args)
            self.cloud["stage"][0]["size"] = 1
            return response
        with patch.object(self.quark, "save_file", side_effect=wrong_size):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, ["saved-k"])
        self.assertEqual(self.locate("old")[1]["size"], self.small)
        self.assertTrue(self.quark.do_save_task(self.task))

    def test_interrupted_cleanup_reuses_the_verified_winner_and_preserves_the_receipt(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        with patch.object(self.quark, "delete", return_value={"code": 503}):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.task["upgrade_pending"][self.name + ".mkv"]["fid"], "saved-k")
        tree = self.quark.do_save_task(self.task)
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertEqual(tree.get_node("saved-k").data["replaced_video_names"], [self.name + ".mp4"])
        self.assertNotIn("upgrade_pending", self.task)
        self.assertFalse(self.quark.do_save_task(self.task))

    def test_old_upgrade_directories_and_backups_do_not_prove_a_pending_download(self):
        target = self.name + ".mkv"
        stage_name = ".qas-upgrade-" + hashlib.sha256(f"source/k/{target}/{self.big}".encode()).hexdigest()[:24]
        self.cloud["dest"] = [media("winner", target, self.big),
                              media("old", target + ".qas-old.bak", self.small),
                              media("stage", stage_name, None, folder=True)]
        for contents in ([], [media("foreign", "other.mkv", self.big)]):
            self.cloud["stage"] = contents
            self.assertFalse(self.quark.do_save_task(self.task))
        self.task["upgrade_pending"] = {target: {
            "fid": "different", "size": self.big, "old": {"old": target},
            "stage_name": stage_name, "stage_fid": "stage"}}
        self.assertFalse(self.quark.do_save_task(self.task))
        self.quark.delete.assert_not_called()
        self.quark.rename.assert_not_called()
        self.quark.save_file.assert_not_called()

    def test_historical_backup_survives_larger_upgrade_and_ambiguous_move(self):
        target = self.name + ".mkv"
        backup = target + ".qas-history.bak"
        self.cloud["dest"] = [media("old", target, self.small),
                              media("history", backup, self.small // 2)]
        def lost_reply(fids, dest):
            self.move(fids, dest)
            return {"code": 503}
        with patch.object(self.quark, "move_files", side_effect=lost_reply):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.task["shareurl"] = "https://pan.quark.cn/s/changed"
        self.assertTrue(self.quark.do_save_task(self.task).contains("saved-k"))
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, ["old", "stage"])
        self.assertEqual(self.locate("history")[1]["file_name"], backup)
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertNotIn("upgrade_pending", self.task)

    def test_delayed_listing_after_move_is_verified_before_removing_old_video(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        delays = [True, True]
        def delayed(fid):
            files = self.cloud[fid]
            if fid == "dest" and delays and any(f["fid"] == "saved-k" for f in files):
                self.assertNotIn("old", self.recycled)
                delays.pop()
                return self.listing([f for f in files if f["fid"] != "saved-k"])
            return self.listing(files)
        with patch.object(self.quark, "ls_dir", side_effect=delayed), patch.object(qas.time, "sleep"):
            tree = self.quark.do_save_task(self.task)
        self.assertTrue(tree.contains("saved-k"))
        self.assertEqual(delays, [])
        self.assertEqual(self.recycled, ["old", "stage"])

    def test_empty_stage_delete_failure_never_blocks_or_duplicates_download(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        def fail_cleanup(fids):
            return {"code": 503} if fids == ["stage"] else self.delete(fids)
        with patch.object(self.quark, "delete", side_effect=fail_cleanup):
            first = self.quark.do_save_task(self.task)
            self.assertTrue(first.contains("saved-k"))
            self.assertFalse(self.quark.do_save_task(self.task))
        self.task["shareurl"] = "https://pan.quark.cn/s/changed"
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, ["old", "stage"])
        self.assertEqual(self.jobs, [["saved-k"]])

    def test_lost_delete_response_preserves_the_download_and_forgets_absent_stage(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        def lost_reply(fids):
            self.delete(fids)
            return {"code": 503 if fids == ["stage"] else 0}
        with patch.object(self.quark, "delete", side_effect=lost_reply):
            self.assertTrue(self.quark.do_save_task(self.task).contains("saved-k"))
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertNotIn("upgrade_cleanup", self.task)
        self.assertEqual(self.recycled, ["old", "stage"])

    def test_failed_transfer_leaves_empty_stage_for_confirmed_cleanup_after_source_change(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        with patch.object(self.quark, "save_file", return_value={"code": 503}):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.assertIn("stage", self.task["upgrade_cleanup"])
        self.assertEqual(self.recycled, [])
        self.task["shareurl"] = "https://pan.quark.cn/s/changed"
        self.sources[""] = [media("m", "21.mp4", self.small)]
        self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, ["stage"])
        self.assertEqual(self.locate("old")[1]["size"], self.small)

    def test_delayed_transfer_after_lost_reply_is_reused_before_cleanup(self):
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small)]
        with patch.object(self.quark, "query_task", return_value={"code": 504}):
            self.assertFalse(self.quark.do_save_task(self.task))
        self.assertEqual(self.recycled, [])
        self.assertTrue(self.quark.do_save_task(self.task).contains("saved-k"))
        self.assertEqual(self.recycled, ["old", "stage"])
        self.assertEqual(self.jobs, [["saved-k"]])

    def test_cleanup_needs_recorded_id_name_and_an_empty_directory(self):
        names = [".qas-upgrade-" + c * 24 for c in "abcd"]
        self.cloud["dest"] = [media("saved-k", self.name + ".mkv", self.big)]
        for name, fid in zip(names, ["untracked", "foreign", "nonempty", "wrong-name"]):
            self.cloud["dest"].append(media(fid, name, None, folder=True))
            self.cloud[fid] = []
        self.cloud["nonempty"].append(media("other", "other.mkv", self.big))
        self.task["upgrade_cleanup"] = {"absent": names[1], "nonempty": names[2], "wrong-name": "other"}
        self.assertFalse(self.quark.do_save_task(self.task))
        self.quark.delete.assert_not_called()
        self.assertEqual(self.cloud["nonempty"][0]["fid"], "other")
        self.assertEqual(self.task["upgrade_cleanup"], {"nonempty": names[2]})

    def test_smaller_raw_file_owned_by_the_task_is_upgraded_before_renaming(self):
        self.task["rename_pending"] = {"old": {"original": "21.mkv", "renamed": self.name + ".mkv", "path": self.root}}
        self.cloud["dest"] = [media("old", "21.mkv", self.small)]
        tree = self.quark.do_save_task(self.task)
        self.assertEqual(tree.get_node("saved-k").data["size"], self.big)
        self.assertEqual(self.locate("saved-k")[1]["file_name"], self.name + ".mkv")
        self.assertIn("old", self.recycled)

    def test_shared_directory_bare_episode_cannot_replace_another_tasks_video(self):
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="")
        self.cloud["dest"] = [media("foreign", "21.mp4", self.small)]
        self.sources[""] = [media("k", "21.mkv", self.big)]
        self.assertFalse(self.quark.do_save_task(self.task))
        self.quark.mkdir.assert_not_called()
        self.assertEqual(self.recycled, [])


if __name__ == "__main__":
    unittest.main()
