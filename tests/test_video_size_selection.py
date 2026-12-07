import contextlib
import copy
import io
import unittest
from unittest.mock import patch

import quark_auto_save as qas


def media(fid, name, size, *, folder=False):
    return {"fid": fid, "file_name": name, "size": size, "dir": folder, "share_fid_token": "dummy"}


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
        self.cloud["dest"] = [media("old", self.name + ".mp4", self.small), media("sub", self.name + ".ass", 123),
                              media("other", self.name + "0.mkv", 123)]
        tree = self.quark.do_save_task(self.task)
        self.assertCountEqual(self.recycled, ["old", "stage"])
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertEqual(tree.get_node("saved-k").data["replaced_video_names"], [self.name + ".mp4"])
        self.assertEqual(self.task["aria2_pending"], {"unrelated": "/keep"})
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
        tree = self.quark.do_save_task(self.task)
        self.assertEqual(self.jobs, [["saved-k"]])
        self.assertEqual(tree.get_node("saved-k").data["replaced_video_names"], [self.name + ".mp4"])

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
