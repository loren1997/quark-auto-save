import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import quark_auto_save as qas


TITLE = "雪中悍刀行 (2026)"
LINK = "https://pan.quark.cn/s/testversion"
DRAMA = "Sword.Snow.Stride.2021.S01E01.WEB-DL.2160p.H265.AAC-CatWEB.mp4"
GUARD = {"year": 2026, "reject_years": [2021], "duration_seconds": [1603, 1628, 1693, 1841, 1876]}


def video(name, fid="v", duration=0, size=1):
    return {"fid": fid, "file_name": name, "share_fid_token": "fixture",
            "dir": False, "duration": duration, "size": size}


def folder(name, letter="a"):
    return {"fid": letter * 32, "file_name": name, "dir": True}


def listing(*items, title="", path=()):
    return {"code": 0, "data": {"list": list(items), "share": {"title": title}, "full_path": list(path)}}


class ResourceVersionTests(unittest.TestCase):
    def setUp(self):
        self.q = qas.Quark()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.q.resource_history_path = str(Path(directory) / "history.json")
        self.q.savepath_fid["/cartoon"] = "dest"
        self.task = {"taskname": TITLE, "resource_type": "anime", "version_guard": GUARD,
                     "resource_id": "bangumi:42", "shareurl": LINK, "search_aliases": ["Sword Snow Stride"],
                     "savepath": "/cartoon", "pattern": qas.MEDIA_PATTERN, "replace": "{TASKNAME}.S01E{E}.{EXT}"}
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(qas, "CONFIG_DATA", {"tasklist": [self.task]}))
        self.token = self.enterContext(patch.object(self.q, "get_stoken",
                                                   return_value={"status": 200, "data": {"stoken": "fixture"}}))
        self.detail = self.enterContext(patch.object(self.q, "get_detail"))
        self.enterContext(patch.object(self.q, "ls_dir", return_value=listing()))
        self.save = self.enterContext(patch.object(
            self.q, "_save_media_batch", side_effect=lambda items, *_: ["new-" + item["fid"] for item in items]))
        self.enterContext(patch.object(self.q, "rename", return_value={"code": 0}))

    def find(self, title=TITLE, *, link=LINK, gaps=None, latest=False, task=None):
        return self.q._find_described_video_resource(
            task or self.task, [{"taskname": title, "shareurl": link}], set(), self.task["search_aliases"],
            set(), 8, gaps, latest=latest)

    def test_explicit_conflicts_stop_before_token_even_without_guard(self):
        for task in (self.task, dict(self.task, version_guard=None)):
            for title in ("雪中悍刀行 (2021) 4K", "【电视剧】雪中悍刀行", "雪中悍刀行 真人版",
                          "Sword Snow Stride (2021)", "雪中悍刀行（２０２１）【国漫】", "雪中悍刀行 劇版"):
                with self.subTest(title=title):
                    self.assertTrue(qas.resource_version_conflict(task, {"taskname": title}))
                    self.assertFalse(self.find(title, task=task)["success"])
        self.token.assert_not_called()

    def test_only_link_bound_titles_can_supply_or_contradict_year_and_type(self):
        right, wrong = LINK + "1", LINK + "2"
        body = f"【电视剧】雪中悍刀行 (2021)\n{wrong}\n【国漫】雪中悍刀行\n{right}"
        for link, allowed in ((right, True), (wrong, False)):
            row = {"taskname": TITLE, "content": body, "shareurl": link}
            self.assertEqual(qas.resource_description_matches(self.task, row, []), allowed)
        candidate = {"taskname": "[2021-08-05] 雪中悍刀行 (2026)", "shareurl": LINK, "source": "CloudSaver"}
        self.assertTrue(qas.resource_description_matches(self.task, dict(candidate,
            content="名称：雪中悍刀行 描述：电视剧版首次于2021年播出"), []))
        self.assertFalse(qas.resource_description_matches(self.task, dict(candidate,
            content="名称：雪中悍刀行 (2021) 描述：动画"), []))
        self.assertFalse(qas.resource_version_conflict(self.task, {"taskname": "雪中悍刀行 [1920x1080]"}))
        self.assertTrue(qas.resource_version_conflict({"taskname": TITLE, "year": 2026},
                                                      {"taskname": "雪中悍刀行 (2021)"}))

    def test_title_words_are_not_version_tags_and_fid_is_not_needed_for_title_checks(self):
        task = dict(self.task, taskname="目标动画 (2026)")
        self.detail.return_value = listing({"dir": False, "file_name": "01.mkv"}, title="目标动画")
        self.assertFalse(self.find("目标动画", task=task)["success"])
        self.assertTrue(self.find("【动画】目标动画", task=task)["success"])

    def test_wrong_version_rejected_at_each_level_and_never_used_for_gaps(self):
        old = folder("雪中悍刀行 (2021) 4K")
        leaf = folder("无标题", "b")
        for link, detail in (
            (LINK, listing(video(DRAMA, duration=2935), title=TITLE)),
            (LINK, listing(video("01.mkv"), title=old["file_name"])),
            (LINK, listing(old)),
            (LINK + "#/list/share/" + leaf["fid"], listing(video("01.mkv"), path=[old, leaf], title=TITLE)),
        ):
            with self.subTest(link=link, detail=detail):
                self.detail.return_value = detail
                self.assertFalse(self.find(link=link)["success"])
                self.assertFalse(self.find(link=link, gaps={1})["success"])
                self.assertFalse(self.q.verify_resource_link(self.task, link)["success"])
                self.assertFalse(self.q.do_save_task(dict(self.task, shareurl=link), original_only=True))
        self.save.assert_not_called()

    def test_untyped_tasks_keep_legacy_behavior_and_sequels_keep_series_year(self):
        task = {"taskname": TITLE, "replace": self.task["replace"]}
        self.detail.return_value = listing(video(DRAMA))
        self.assertTrue(self.find("雪中悍刀行 (2021)", task=task)["success"])
        task = dict(task, taskname="一念永恒 (2020)", resource_type="anime", replace="{TASKNAME}.S04E{E}.{EXT}")
        self.detail.return_value = listing(video("S04E03.2026.mp4"))
        self.assertTrue(self.find("一念永恒 第四季 (2026)", task=task)["success"])
        self.assertFalse(qas.resource_description_matches(task, {"taskname": "一念永恒 第三季 (2026)"}, []))

    def test_yearless_choices_need_real_evidence_not_episode_count_or_english_name(self):
        for files, accepted in (
            ([video("Sword.Snow.Stride.S01E38.mkv", duration=2935)], False),
            ([video("S01E02.mkv", duration=1876)], False),
            ([video("S01E02.mkv", "a", 1876), video("S01E02.mp4", "b", 1628)], False),
            ([video("S01E02.mkv", "a", 1876), video("S01E03.mkv", "b", 1876)], False),
            ([video("02.mkv", "a", 1876), video("03.mkv", "b", 1628)], True),
        ):
            self.detail.return_value = listing(*files)
            self.assertEqual(self.find("雪中悍刀行")["success"], accepted)
        self.detail.return_value = listing(video("Sword.Snow.Stride.S01E38.mkv", duration=2935))
        self.assertTrue(self.find("【国漫】Sword Snow Stride")["success"])
        self.assertTrue(self.find("雪中悍刀行 动画版")["success"])
        self.detail.return_value = listing(video("01.mkv"), title="【国漫】雪中悍刀行")
        self.assertTrue(self.q.verify_resource_link(self.task, LINK)["success"])

    def test_mixed_parent_with_six_anime_episodes_and_38_drama_episodes(self):
        main, drama = folder("樰ф猂ㄉ行"), folder("剧版", "b")
        title = "雪中悍刀行\u200e (2026) 4K SDR 10bit DDP2.0+HiFi 中字【1.7GB/集】更06集，附剧版"
        post = {"taskname": title, "content": "名称：" + title, "source": "CloudSaver", "shareurl": LINK}
        self.assertTrue(qas.resource_description_matches(self.task, post, []))
        self.assertFalse(self.find("雪中悍刀行 (2021) 剧版，附动画版")["success"])
        self.detail.return_value = listing(video("01.mkv", duration=2935), video("02.mkv", duration=2841))
        self.assertFalse(self.find(title)["success"])
        anime = [video(f"{i:02}.mkv", str(i), seconds)
                 for i, seconds in enumerate([1754, 1876, 1628, 1841, 1603, 1693], 1)]
        tree = {0: listing(main, title=main["file_name"]),
                main["fid"]: listing(*anime, drama, path=[main], title=main["file_name"]),
                drama["fid"]: listing(*(video(f"{i:02}.mkv", f"tv{i}", 2880) for i in range(1, 39)),
                                       path=[main, drama])}
        self.detail.side_effect = lambda _p, _s, fid, **_kw: tree[fid]
        result = self.find(title, latest=True)
        self.assertEqual(result["candidate"]["pdir_fid"], main["fid"])
        self.assertFalse(self.find(title, gaps={38})["success"])
        self.assertEqual(self.find(title, gaps={5})["candidate"]["episode_fids"], {"5": 5})
        self.task["shareurl"] = result["candidate"]["shareurl"]
        for original in (True, False):
            with self.subTest(original=original):
                self.save.reset_mock()
                saved = self.q.do_save_task(self.task, original_only=original)
                self.assertTrue(saved)
                self.assertEqual([f["fid"] for f in self.save.call_args.args[0]], ["1", "2", "3", "4", "5", "6"])
        self.assertNotIn(drama["fid"], [call.args[2] for call in self.detail.call_args_list])

    def test_legacy_title_receipt_is_not_proof_of_target_year(self):
        qas.Config.remember_resources(self.q.resource_history_path, [self.task], matched_task=self.task)
        self.detail.return_value = listing(video("01.mkv"))
        history = qas.Config.resource_history(self.q.resource_history_path)
        self.assertFalse(self.q._find_described_video_resource(
            self.task, history, set(), [], set(), 5, None, from_history=True)["success"])
        self.assertFalse(self.q.do_save_task(self.task, original_only=True))
        self.save.assert_not_called()

    def test_old_record_cannot_hide_new_post_or_override_conflicting_bound_title(self):
        qas.Config.remember_resources(self.q.resource_history_path, [self.task], matched_task=self.task)
        history = qas.Config.resource_history(self.q.resource_history_path)
        self.detail.return_value = listing(video("01.mkv"))
        visited = set()
        self.assertFalse(self.q._find_described_video_resource(
            self.task, history, set(), [], visited, 5, None, from_history=True)["success"])
        live = [{"taskname": "【国漫】雪中悍刀行", "shareurl": LINK}]
        self.assertTrue(self.q._find_described_video_resource(self.task, live, set(), [], visited, 5, None)["success"])
        history[0]["source_post"] = {"title": "雪中悍刀行 电视剧", "shareurl": LINK,
                                     "page_url": "https://meijusou.com/post/fixture"}
        self.assertFalse(qas._has_title_evidence(self.task, history[0]))
        self.assertTrue(self.find("【动漫】雪中悍刀行")["success"])
        self.assertTrue(self.q.do_save_task(self.task, original_only=True))
        self.save.reset_mock()
        self.detail.return_value = listing(video(DRAMA))
        self.assertFalse(self.q.do_save_task(self.task, original_only=True))
        self.save.assert_not_called()

    def test_conflict_checked_again_before_save_even_if_replacement_changed(self):
        self.detail.return_value = listing(video(DRAMA, size=9000), title=TITLE)
        candidate = {"pwd_id": "testversion", "stoken": "fixture", "pdir_fid": 0, "version_confirmed": True}
        with patch.object(self.q, "repair_share", return_value=candidate), \
                patch.object(self.q, "_upgrade_video") as upgrade:
            self.assertFalse(self.q.do_save_task(self.task, latest=True))
        upgrade.assert_not_called()
        self.save.assert_not_called()

    def test_mixed_files_filtered_before_rename_and_size_selection(self):
        self.detail.return_value = listing(video(DRAMA, "old", 2935, 8000), video("S01E02.2021.mp4", "old2"),
                                           video("S01E01.2026.mkv", "right", 1754, 500),
                                           video("S01E01.2021.zh.srt", "subtitle"), video("02.mp4", "unknown"))
        self.assertTrue(self.q.do_save_task(self.task, original_only=True))
        self.assertEqual([item["fid"] for item in self.save.call_args.args[0]], ["right"])

    def test_typed_subscription_identity_and_ai_ordering(self):
        tv = dict(self.task, resource_id="tvmaze:52:s1", resource_type="tv", version_guard=None)
        self.assertIsNone(qas.Config.existing_subscription([tv], "bangumi:42", TITLE, "anime"))
        self.assertIs(qas.Config.existing_subscription([tv], "other", TITLE), tv)
        self.assertTrue(qas.resource_version_conflict(tv, {"taskname": "【国漫】雪中悍刀行"}))
        old, good = ({"taskname": name, "shareurl": LINK + str(i)}
                     for i, name in enumerate(["雪中悍刀行 (2021)", TITLE]))
        ai = Mock(side_effect=lambda q, rows, c, **options: (rows, ""))
        with patch("app.sdk.search_ai.rerank", ai):
            qas._order_search_candidates(self.task, [old, good], [], {"source": {"search_ai": {"enable": True}}})
        self.assertEqual(ai.call_args.args[1], [good])
        self.assertEqual(ai.call_args.kwargs, {"season": 1, "resource_type": "anime", "year": 2026})


if __name__ == "__main__":
    unittest.main()
