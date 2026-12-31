import contextlib
import copy
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import quark_auto_save as qas
from media_files import is_media_file, is_video_file, video_stem
from plugins.aria2 import Aria2


def file(fid, name, directory=False):
    return {"fid": fid, "file_name": name, "dir": directory,
            "share_fid_token": "test-token", "obj_category": "video"}


class MediaTransferTests(unittest.TestCase):
    def test_ambiguous_placeholders_do_not_create_empty_or_false_episode_names(self):
        self.task.update(taskname="测试剧 (2026)", replace="{TASKNAME}.S01E{E}.{EXT}")
        self.source[""] = [file(str(n), f"{n}.mp4") for n in (1111, 222, 333, 4)]
        self.assertEqual(qas._last_video_episode(self.task, self.source[""]), 4)
        self.assertFalse(qas._episode_repair_files(self.task, self.source[""], {222, 333}))
        self.account.do_save_task(self.task)
        self.assertEqual([item["file_name"] for item in self.target], ["测试剧 (2026).S01E4.mp4"])
        self.assertEqual(video_stem("测试剧.S01E4.mp4"), video_stem("测试剧.S01E04.mkv"))
        self.assertNotEqual(video_stem("测试剧.S01E4.mp4"), video_stem("测试剧.S02E04.mp4"))
        self.assertEqual(qas.MagicRename().media_name(r".*\.mp4$", self.task["replace"], "1111.mp4"), "1111.mp4")

    def test_legitimate_long_series_keeps_repeated_episode_numbers(self):
        self.task.update(taskname="测试剧 (2026)", replace="{TASKNAME}.S01E{E}.{EXT}")
        self.source[""] = [file(n, f"{n}.mp4") for n in ("1111", "221", "222", "333", "334", "S01E444")]
        self.account.do_save_task(self.task)
        self.assertEqual({item["file_name"] for item in self.target},
                         {f"测试剧 (2026).S01E{n}.mp4" for n in (221, 222, 333, 334, 444)})

    def test_drop_only_proven_obsolete_queued_versions_without_requeueing(self):
        name = "测试剧.S01E04.mp4"
        def entry():
            return {"path": "/cartoon/" + name, "size": 20, "replaced_video_names": [name]}
        self.task["aria2_pending"] = {
            "old": entry(), "gone": entry(), "other": dict(entry(), path="/elsewhere/" + name),
            "largest": dict(entry(), size=50), "staged": dict(entry(), stage=".qas-123.part"),
            "unrelated": entry(), "current": dict(entry(), size=30)}
        listing = [dict(file("current", name), size=30), file("old", name + ".qas-old.bak"),
                   file("unrelated", "另一部作品.mp4")]
        qas._discard_superseded_downloads(self.task, "/cartoon", {f["file_name"]: f for f in listing})
        self.assertEqual(set(self.task["aria2_pending"]), {"other", "largest", "staged", "unrelated", "current"})

    def test_2160p_follows_the_task_filter_and_keeps_fixed_output_season(self):
        self.task.update(taskname="斗罗大陆Ⅱ绝世唐门 (2026)", pattern=r"^.*4K.*\.(mp4|mkv|mov|avi|flv|wmv)$",
                         replace="{TASKNAME}.S01E{E}.{EXT}")
        self.source[""] = [
            file("181", "S02E181.2023.2160p.WEB-DL.H265.DDP2.0.mkv"),
            file("182", "S02E182.2023.2160p.WEB-DL.H.265.DDP2.0.mkv"),
            file("low", "S02E181.2023.1080p.WEB-DL.H265.DDP2.0.mkv"),
        ]
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [])
        self.assertIn("跳过 2 个标有 2160p", log.getvalue())
        self.assertEqual(qas._last_video_episode(self.task, self.source[""], source_season=2), 0)
        self.task["pattern"] = r"(?i)^.*(?:4k|2160p).*\.(?:mp4|mkv|mov|avi|flv|wmv)$"
        self.account.do_save_task(self.task)
        self.assertEqual({item["file_name"] for item in self.target},
                         {f"斗罗大陆Ⅱ绝世唐门 (2026).S01E{n}.mkv" for n in (181, 182)})
        self.assertEqual(qas._last_video_episode(self.task, self.source[""]), 0)
        self.assertEqual(qas._last_video_episode(self.task, self.source[""], source_season=2), 182)
        self.assertIsNone(qas._resource_episode_number(dict(self.task, taskname="其他作品 第3季"),
                          self.source[""][0]["file_name"], title_matched=True, source_season=2))

    def setUp(self):
        self.account = qas.Quark()
        self.task = {"taskname": "测试剧", "shareurl": "https://pan.quark.cn/s/original",
                     "savepath": "/cartoon", "pattern": r"(?i).*\.mp4$", "replace": ""}
        self.account.savepath_fid = {"/cartoon": "destination"}
        self.saved, self.target = [], []
        self.source = {"": [file("v", "01.mp4"), file("s", "01.srt"), file("j", "广告.jpg")]}
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(qas, "CONFIG_DATA", {"auto_repair": True}))
        self.enterContext(patch.object(self.account, "get_stoken", return_value={"status": 200, "data": {"stoken": "token"}}))
        self.enterContext(patch.object(self.account, "get_detail", side_effect=lambda _p, _s, fid, **_kw: {
            "code": 0, "data": {"list": copy.deepcopy(self.source[str(fid or "")])}}))
        self.enterContext(patch.object(self.account, "ls_dir", side_effect=lambda _fid: {
            "code": 0, "data": {"list": copy.deepcopy(self.target)}}))
        self.enterContext(patch.object(self.account, "save_file", side_effect=self.save))
        self.enterContext(patch.object(self.account, "query_task", side_effect=lambda task: {
            "code": 0, "data": {"save_as": {"save_as_top_fids": ["saved-" + fid for fid in self.saved[int(task)][0]]}}}))
        self.renaming = self.enterContext(patch.object(self.account, "rename", side_effect=self.rename))
        self.deletion = self.enterContext(patch.object(self.account, "delete"))

    def save(self, fids, tokens, target, share, stoken):
        self.assertEqual(target, "destination")
        all_files = {item["fid"]: item for files in self.source.values() for item in files}
        for fid in fids:
            self.assertTrue(is_media_file(all_files[fid]))
            self.assertFalse(all_files[fid]["dir"])
            item = copy.deepcopy(all_files[fid])
            item["fid"] = "saved-" + fid
            self.target.append(item)
        self.saved.append((fids, share))
        return {"code": 0, "data": {"task_id": str(len(self.saved) - 1)}}

    def rename(self, fid, name):
        next(item for item in self.target if item["fid"] == fid)["file_name"] = name
        return {"code": 0}

    def test_only_video_and_subtitle_even_with_legacy_video_pattern(self):
        self.source[""] += [file("exe", "a.mp4.exe"), file("zip", "电影.zip"), file("text", "说明.txt")]
        tree = self.account.dir_check_and_save(self.task, "original", "token")
        self.assertEqual(self.saved, [(["v", "s"], "original")])
        self.assertEqual(tree.size(), 3)

    def test_subtitles_are_not_deduplicated_against_same_stem_video(self):
        self.task["ignore_extension"] = True
        self.target = [file("existing", "01.mp4")]
        self.account.dir_check_and_save(self.task, "original", "token")
        self.assertEqual(self.saved, [(["s"], "original")])

    def test_nested_media_are_flattened_and_renamed_without_folder_transfer(self):
        self.source = {"": [file("wrap", "分享包装", True)],
                       "wrap": [file("nested", "更新目录", True), file("ad", "广告.png")],
                       "nested": [file("v", "[10月] 测试剧 02 [完全无修版] .mp4"), file("s", "02.srt"), file("txt", "加群.txt")]}
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}", update_subdir_resave_mode=True)
        self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [(["v", "s"], "original")])
        self.assertEqual({f["file_name"] for f in self.target}, {"测试剧 S01E02.mp4", "测试剧 S01E02.srt"})
        self.deletion.assert_not_called()

    def test_default_rename_passes_frame_rate_tagged_episodes_to_download_tree(self):
        self.task.update(taskname="我们生活在南京 (2026)", resource_id="tv:example",
                         resource_type="tv", pattern=qas.MEDIA_PATTERN)
        self.source[""] = [file(n, f"S01E{n}_4K_HDR_60fps.mkv") for n in ("01", "02", "03")]
        tree = self.account.do_save_task(self.task, original_only=True)
        expected = {f"saved-{n}": f"我们生活在南京 (2026) S01E{n}.mkv" for n in ("01", "02", "03")}
        self.assertEqual({item["fid"]: item["file_name"] for item in self.target}, expected)
        self.assertEqual({node.data["fid"]: node.data["path"] for node in tree.all_nodes() if not node.is_root()},
                         {fid: f"/cartoon/{name}" for fid, name in expected.items()})

    def test_web_release_download_tree_uses_the_task_name_instead_of_raw_tags(self):
        self.task.update(taskname="梦响年代 (2026)", resource_id="tv:example",
                         resource_type="tv", pattern=qas.MEDIA_PATTERN)
        self.source[""] = [file(n, f"S01E{n}.2026.2160p.60fps.HQ.WEB-DL.H265.10bit.DTS.5.1.mkv")
                           for n in ("01", "02", "03")]
        tree = self.account.do_save_task(self.task, original_only=True)
        expected = {f"saved-{n}": f"梦响年代 (2026) S01E{n}.mkv" for n in ("01", "02", "03")}
        self.assertEqual({item["fid"]: item["file_name"] for item in self.target}, expected)
        self.assertEqual({node.data["fid"]: node.data["path"] for node in tree.all_nodes() if not node.is_root()},
                         {fid: f"/cartoon/{name}" for fid, name in expected.items()})

    def test_download_tree_receives_renamed_compact_and_yk_releases(self):
        self.task.update(taskname="测试剧 (2026)", pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.source[""] = [file("1", "S01E01.2026.2160p.YK.HQ.WEB-DL.H265.DV.DTS.mkv"),
                           file("2", "S01E02 4KHQHDR60FPS-GyWEB.mp4")]
        tree = self.account.do_save_task(self.task, original_only=True)
        names = {"测试剧 (2026) S01E01.mkv", "测试剧 (2026) S01E02.mp4"}
        self.assertEqual({item["file_name"] for item in self.target}, names)
        self.assertEqual({node.data["path"] for node in tree.all_nodes() if not node.is_root()},
                         {f"/cartoon/{name}" for name in names})

    def test_unresolved_bare_episode_never_reaches_download_tree_with_strict_template(self):
        self.task.update(taskname="测试剧 (2026)", pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.source[""] = [file("1", "S01E01-E02.4K.mkv"), file("2", "S01E02.未知标签.mkv"),
                           file("3", "S01E03.2026.2160p.YK.WEB-DL.H.265.DTS5.1.mkv")]
        tree = self.account.do_save_task(self.task, original_only=True)
        self.assertEqual([item["file_name"] for item in self.target], ["测试剧 (2026) S01E03.mkv"])
        self.assertEqual([node.data["path"] for node in tree.all_nodes() if not node.is_root()],
                         ["/cartoon/测试剧 (2026) S01E03.mkv"])

    def test_subtitles_only_are_not_saved_and_trigger_new_resource_lookup(self):
        self.source[""] = [file("s", "01.srt"), file("txt", "说明.txt")]
        with patch.object(self.account, "repair_share", return_value=None) as repair:
            self.account.do_save_task(self.task)
        repair.assert_called_once_with(self.task, reason="分享不含视频")
        self.assertEqual(self.saved, [])

    def test_verified_replacement_is_used_after_no_video(self):
        self.source = {"": [file("s", "01.srt")], "alternative": [file("v", "02.mp4")]}
        candidate = {"pwd_id": "other", "stoken": "token", "pdir_fid": "alternative"}
        with patch.object(self.account, "repair_share", return_value=candidate) as repair:
            self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [(["v"], "other")])
        repair.assert_called_once()

    def test_unverified_legacy_automatic_link_is_retained_until_its_post_is_confirmed(self):
        selected = "a" * 32
        self.task.update(taskname="诛仙(2022)", replace="{TASKNAME}.S04E{E}.{EXT}",
                         shareurl=f"https://pan.quark.cn/s/original#/list/share/{selected}")
        original = self.task["shareurl"]
        listing = {"code": 0, "data": {"list": [file("v", "01.mp4")], "full_path": [
            file("b" * 32, "W 嘸仩鉮渧 [更新至662集]", True), file(selected, "4K", True)]}}
        for latest in (True, False):
            with self.subTest(latest=latest), patch.object(self.account, "repair_share", return_value=None) as repair, \
                    patch.object(self.account, "get_detail", return_value=listing) as detail:
                self.task["repair_history"] = [{"to_id": "original"}]
                self.assertFalse(self.account.do_save_task(self.task, latest=latest))
                self.assertEqual(self.task["shareurl"], original)
                self.assertEqual(self.saved, [])
                self.renaming.assert_not_called()
                detail.assert_not_called()
                repair.assert_called_once()

    def test_verified_leaf_transfers_only_its_own_video_and_subtitle(self):
        self.source[""].append(file("foreign", "另一部作品", True))
        self.source["foreign"] = [file("foreign-video", "02.mp4"), file("foreign-subtitle", "02.srt")]
        candidate = {"pwd_id": "original", "stoken": "token", "pdir_fid": 0}
        with patch.object(self.account, "repair_share", return_value=candidate):
            self.account.do_save_task(self.task, latest=True)
        self.assertEqual(self.saved, [(["v", "s"], "original")])

    def test_manual_original_runs_saved_folder_and_does_not_search_for_episode_gaps(self):
        folder = "a" * 32
        self.task.update(shareurl=f"https://pan.quark.cn/s/original?pwd=ABCD#/list/share/{folder}",
                         resource_id="bangumi:42", resource_type="anime", shareurl_ban="旧失效记录",
                         pattern=qas.MEDIA_PATTERN, replace="{TASKNAME}.S01E{E}.{EXT}")
        self.source[folder] = [file("v1", "01.mp4"), file("v3", "03.mp4"), file("s", "03.srt")]
        url = self.task["shareurl"]

        def detail(share, token, fid, **kwargs):
            self.assertEqual((share, token, fid), ("original", "token", folder))
            return {"code": 0, "data": {"list": copy.deepcopy(self.source[fid]),
                    "full_path": [file(folder, "本季", True)]}}

        with patch.object(self.account, "get_detail", side_effect=detail), \
                patch.object(self.account, "_video_leaf_folders") as leaves, \
                patch.object(self.account, "repair_share") as repair, \
                patch.object(self.account, "find_valid_resource") as find, \
                patch.object(self.account, "repair_episode_gaps") as gaps:
            tree = self.account.do_save_task(self.task, original_only=True)
        self.account.get_stoken.assert_called_once_with("original", "ABCD")
        leaves.assert_not_called()
        repair.assert_not_called()
        find.assert_not_called()
        gaps.assert_not_called()
        self.assertEqual(self.saved, [(["v1", "v3", "s"], "original")])
        self.assertTrue(tree)
        self.assertEqual({f["file_name"] for f in self.target},
                         {"测试剧.S01E01.mp4", "测试剧.S01E03.mp4", "测试剧.S01E03.srt"})
        self.assertNotIn("shareurl_ban", self.task)
        self.assertEqual(self.task["shareurl"], url)

    def test_original_mode_requires_readable_video_share_before_running_pending_downloads(self):
        self.task.update(aria2_pending={"v": "/cartoon/01.mp4"}, addition={"aria2": {"auto_download": True}})
        self.target = [file("saved-v", "01.mp4")]
        self.source[""] = [file("v", "01.mp4")]
        plugin = Mock(spec=["is_active", "run"], is_active=True)
        plugin.run.return_value = None
        with patch.object(qas.Config, "load_plugins", return_value=({"aria2": plugin}, {}, {})), \
                patch.object(self.account, "update_savepath_fid"), patch.object(self.account, "repair_share") as repair:
            for listing in ({"code": 0, "data": {"list": [file("sub", "01.srt")]}},
                            {"code": 404, "message": "分享已取消"}, {"code": 0, "data": {"truncated": True, "list": []}}):
                with self.subTest(listing=listing), patch.object(self.account, "get_detail", return_value=listing):
                    qas.do_save(self.account, [self.task], original_only=True)
                    plugin.run.assert_not_called()
                    self.assertEqual(self.task["aria2_pending"], {"v": "/cartoon/01.mp4"})
            qas.do_save(self.account, [self.task], original_only=True)
        plugin.run.assert_called_once()
        self.assertIs(plugin.run.call_args.kwargs["tree"], False)
        self.assertEqual(self.saved, [])
        repair.assert_not_called()

    def test_manual_original_reconciles_latest_before_and_after_cloud_save(self):
        plugin = Aria2()
        plugin.is_active = True
        plugin.add_uri = Mock(return_value="b" * 16)
        plugin._make_rpc_request = Mock(side_effect=lambda method, params:
            {"error": {"code": 1, "message": "GID expired is not found"}}
            if method == "aria2.tellStatus" else {"result": []})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "cartoon").mkdir()
        self.enterContext(patch.dict(os.environ, QAS_ARIA2_LOCAL_DIR=str(root)))
        self.enterContext(patch.object(qas.Config, "load_plugins", return_value=({"aria2": plugin}, {}, {})))
        self.enterContext(patch.object(self.account, "update_savepath_fid"))
        self.task.update(taskname="测试剧 (2023)", replace="{TASKNAME}.S01E{E}.{EXT}",
                         addition={"aria2": {"auto_download": True, "download_existing": False}})
        self.source[""] = [dict(file(n, n+" 4KHQ.mp4"), size=100) for n in ("108", "107")]
        name = "测试剧 (2023).S01E108.mp4"
        previous = name.replace("108", "107")
        for already_saved in (True, False):
            with self.subTest(already_saved=already_saved):
                plugin.add_uri.reset_mock()
                self.saved = []
                task = copy.deepcopy(self.task)
                task["aria2_video_sizes"] = {
                    "/downloads/cartoon/" + video_stem(n): {"name": n, "size": 100, "gid": g*16}
                    for n, g in ((name, "a"), (previous, "c"))}
                self.target = [dict(file("saved-107", previous), size=100)]
                if already_saved:
                    self.target.append(dict(file("saved-108", name), size=100))
                with patch.object(self.account, "download", return_value=({"code": 0, "data": [{
                        "fid": "saved-108", "file_name": name, "size": 100,
                        "download_url": "https://example.invalid/video"}]}, "")) as download:
                    qas.do_save(self.account, [task], original_only=True)
                self.assertEqual(self.saved, [] if already_saved else [(["108"], "original")])
                download.assert_called_once_with(["saved-108"])
                plugin.add_uri.assert_called_once()
                options = plugin.add_uri.call_args.args[0][1]
                self.assertEqual((options["dir"], options["out"]), ("/downloads/cartoon", name))
                self.assertEqual(list(task["aria2_tracking"]), ["saved-108"])
                self.assertEqual(list(task["aria2_video_sizes"]), ["/downloads/cartoon/" + video_stem(previous)])
                self.assertFalse(task["addition"]["aria2"]["download_existing"])
                self.assertNotIn("manual_latest", task)

    def test_partial_scan_never_saves_subtitles_or_requests_replacement(self):
        for response in ({"code": 503}, {"code": 0, "data": {"list": [], "truncated": True}}):
            with self.subTest(response=response), patch.object(self.account, "get_detail", side_effect=[
                    {"code": 0, "data": {"list": [file("s", "01.srt"), file("d", "next", True)]}}, response]), \
                    patch.object(self.account, "repair_share") as repair:
                self.account.do_save_task(self.task)
                repair.assert_not_called()
                self.assertEqual(self.saved, [])

    def test_existing_raw_files_are_renamed_without_duplicate_transfer(self):
        self.target = [file("existing-v", "01.mp4"), file("existing-s", "01.srt")]
        for source, existing in zip(self.source[""], self.target):
            source["md5"] = existing["md5"] = "content-hash-" + source["fid"]
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        tree = self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [])
        self.assertEqual(self.renaming.call_count, 2)
        self.assertEqual({node.data["path"] for node in tree.all_nodes() if not node.is_root()},
                         {"/cartoon/测试剧 S01E01.mp4", "/cartoon/测试剧 S01E01.srt"})
        self.assertFalse(self.account.do_save_task(self.task))
        self.assertEqual(self.renaming.call_count, 2)

    def test_shared_directory_does_not_claim_another_shows_raw_file(self):
        self.source[""] = [file("show-b", "01.mp4")]
        self.target = [file("show-a", "01.mp4")]
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [])
        self.renaming.assert_not_called()
        self.assertEqual(self.target[0]["file_name"], "01.mp4")

    def test_subtitle_cannot_suppress_video_when_ignoring_extension(self):
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}", ignore_extension=True)
        self.target = [file("existing-subtitle", "测试剧 S01E01.srt")]
        self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [(["v"], "original")])

    def test_failed_rename_retries_only_its_recorded_file_on_next_run(self):
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.renaming.side_effect = None
        self.renaming.return_value = {"code": 1}
        self.account.do_save_task(self.task)
        self.assertEqual(set(self.task["rename_pending"]), {"saved-v", "saved-s"})
        self.renaming.side_effect = self.rename
        self.account.do_save_task(self.task)
        self.assertNotIn("rename_pending", self.task)
        self.assertEqual(len(self.saved), 1)
        self.assertEqual({f["file_name"] for f in self.target}, {"测试剧 S01E01.mp4", "测试剧 S01E01.srt"})

    def test_video_pattern_in_folder_setting_does_not_hide_nested_videos(self):
        self.source = {"": [file("ad", "广告.txt"), file("folder", "更新", True)],
                       "folder": [file("v", "02.mp4")]}
        self.task["update_subdir"] = self.task["pattern"]
        self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [(["v"], "original")])

    def test_rename_failure_keeps_actual_path_and_is_not_retried_twice_in_same_run(self):
        self.task.update(pattern=qas.MEDIA_PATTERN, replace="{TASKNAME} S01E{EXX}.{EXT}")
        self.renaming.side_effect = None
        self.renaming.return_value = {"code": 1}
        tree = self.account.do_save_task(self.task)
        files = [node.data for node in tree.all_nodes() if not node.is_root()]
        self.assertTrue(all(f["rename_failed"] for f in files))
        self.assertEqual({f["path"] for f in files}, {"/cartoon/01.mp4", "/cartoon/01.srt"})
        self.assertEqual(self.renaming.call_count, 2)

    def test_flattening_does_not_overwrite_same_target_name_from_other_folder(self):
        self.source = {"": [file("a", "A", True), file("b", "B", True)],
                       "a": [file("one", "01.mp4")], "b": [file("two", "01.mp4")]}
        self.account.do_save_task(self.task)
        self.assertEqual(self.saved, [(["one"], "original")])

    def test_whitelist_uses_real_extension_not_server_category_or_folder_name(self):
        for name in ("movie.mp4.exe", "poster.png", "readme.txt", "mp4", ".mp4", "movie.zip"):
            self.assertFalse(is_media_file(file("id", name)))
            self.assertFalse(is_video_file(file("id", name)))
        self.assertFalse(is_media_file(file("id", "folder.mp4", True)))
        self.assertTrue(is_video_file(file("id", "MOVIE.MKV")))
        self.assertTrue(is_media_file(file("id", "字幕.ASS")))


if __name__ == "__main__":
    unittest.main()
