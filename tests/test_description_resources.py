import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
import quark_auto_save as qas
from resource_search import search_error_reason


def listing(*files, **extra):
    return {"code": 0, "data": {"list": list(files), **extra}}


def folder(fid, name="任意包装目录"):
    return {"fid": fid, "file_name": name, "dir": True}


def video(name="S04E20_4K.mp4", fid="video"):
    return {"fid": fid, "file_name": name, "dir": False}


class DescriptionResourceTests(unittest.TestCase):
    def setUp(self):
        self.q = qas.Quark()
        self.task = {"taskname": "一念永恒 (2020)", "replace": "{TASKNAME}.S04E{E}.{EXT}",
                     "pattern": r".*\.(mp4|mkv)$", "resource_type": "anime"}
        self.row = {"taskname": "一念永恒 第4季 (2026)", "shareurl": "https://pan.quark.cn/s/abcdef123456?pwd=abcd",
                    "source_type": "telegram_web"}
        self.token = patch.object(self.q, "get_stoken", return_value={"status": 200, "code": 0, "data": {"stoken": "SECRET"}}).start()
        self.addCleanup(patch.stopall)
        self.logs = io.StringIO()
        self.output = contextlib.redirect_stdout(self.logs)
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def find(self, rows=None, **kwargs):
        return self.q._find_verified_resource(self.task, rows or [self.row], set(), [], description_only=True, **kwargs)

    def test_description_matches_title_alias_or_hashtag_but_not_other_work(self):
        for row in (self.row, {"taskname": "网站资源", "content": "名称：一念永恒 第4季"},
                    {"content": "简介\n#国漫 #一念永恒"}, {"taskname": "A Will Eternal (2026)"}):
            self.assertTrue(qas.resource_description_matches(self.task, row, ["A Will Eternal"]))
        for row in ({"taskname": "念永恒"}, {"content": "其他作品 第4季"}, {"content": ""}):
            self.assertFalse(qas.resource_description_matches(self.task, row, []))

    def test_description_contains_title_with_number_promotion_and_hidden_spacing(self):
        for content in ("🔥一念永恒4（2026）国漫·更20集·4K臻彩MAX",
                        "资源推荐：一念永恒全集持续更新，点击获取资源",
                        "【一念\u200b永恒】夸克网盘", "今天分享《一念永恆》第四季"):
            with self.subTest(content=content):
                self.assertTrue(qas.resource_description_matches(self.task, {"content": content}, []))

    def test_disabled_fallback_sources_are_not_reported_as_transport_failure(self):
        self.assertEqual(search_error_reason("没有启用的搜索源，请启用 PanSou、网页搜索或配置 CloudSaver"), "未启用其他索引来源")
        self.assertEqual(search_error_reason("未启用其他索引来源"), "未启用其他索引来源")

    def test_obfuscated_nested_title_uses_innermost_video_folder(self):
        first, leaf = "a" * 32, "b" * 32
        tree = {"0": listing(folder(first, "Y【一!@念!#永!&忄亘】")), first: listing(folder(leaf, "S04")),
                leaf: listing(video())}
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _t, fid, **kw: tree[str(fid)]):
            result = self.find()
        self.assertTrue(result["success"])
        self.assertEqual(result["candidate"]["pdir_fid"], leaf)
        self.assertTrue(result["candidate"]["shareurl"].endswith("?pwd=abcd#/list/share/" + leaf))

    def test_split_character_title_accepts_season_four_at_root_and_direct_folder(self):
        self.task.update(taskname="诛仙(2022)", replace="{TASKNAME}.S04E{E}.{EXT}")
        outer, season = "a" * 32, "b" * 32
        title = "Z【讠朱!@亻山】"
        rows = [{**self.row, "taskname": "诛仙 第4季"}]
        tree = {"0": listing(folder(outer, title), share={"title": title}),
                outer: listing(folder(season, "S04")),
                season: listing(video("S04E17_4K.mp4", "17"), video("S04E18_4K.mp4", "18"))}
        def detail(_share, _token, fid, **options):
            data = tree[str(fid)]
            if options.get("fetch_share_full_path"):
                return listing(*data["data"]["list"], share={"title": title},
                               full_path=[folder(outer, title), folder(season, "S04")])
            return data
        for fragment in ("", "#/list/share/" + season):
            with self.subTest(fragment=fragment), patch.object(self.q, "get_detail", side_effect=detail):
                result = self.find([{**rows[0], "shareurl": rows[0]["shareurl"] + fragment}])
                self.assertTrue(result["success"])
                self.assertEqual(result["candidate"]["pdir_fid"], season)
        rank = qas._resource_directory_ranker(self.task, [])
        for conflicting in ("Z【无!@上!#神!&帝】", "Z【讠朱!@亻山】 S03", "Z【讠朱!@亻水】"):
            self.assertLess(rank(conflicting), 0)

    def test_latest_directory_read_retries_one_temporary_failure_only(self):
        failure = {"status": 503, "code": 1}
        for replies, count, accepted in (([failure, listing(video())], 2, True),
                                         ([failure, failure], 2, False),
                                         ([{"status": 429, "code": 1}], 1, False)):
            with self.subTest(replies=replies), patch.object(self.q, "get_detail", side_effect=replies) as read:
                result = self.q._video_leaf_folders("fixture", "opaque", 0, {"latest": True}, self.task)
                self.assertEqual(bool(result), accepted)
                self.assertEqual(read.call_count, count)

    def test_file_identity_and_year_are_not_checked(self):
        with patch.object(self.q, "get_detail", return_value=listing(video("改写的文件名 (1999) S02E01.mkv"))):
            self.assertTrue(self.find()["success"])

    def test_wrong_show_rejected_at_root_and_in_deep_link(self):
        self.task["taskname"] = "诛仙(2022)"
        row = {**self.row, "taskname": "诛仙 第四季"}
        fid = "b" * 32
        wrong = folder(fid, "W 嘸仩鉮渧 [更新至662集]")
        for fragment, detail in (
            ("", listing(wrong)),
            ("", listing(video("01.mkv"), share={"title": "W 嘸仩鉮渧 [更新至655集]"})),
            ("#/list/share/" + fid, listing(video("01.mkv"), full_path=[wrong])),
            ("#/list/share/" + fid, listing(video("01.mkv"), full_path=[{**wrong, "fid": "a" * 32}, folder(fid, "4K")])),
        ):
            with self.subTest(fragment=fragment, detail=detail), patch.object(self.q, "get_detail", return_value=detail) as fetch:
                self.assertFalse(self.find([{**row, "shareurl": row["shareurl"] + fragment}])["success"])
                self.assertEqual(fetch.call_count, 1)
                self.assertIn("季度与任务不符", self.logs.getvalue())

    def test_collection_prefers_right_work_and_season_over_wrong_or_unlabelled_folders(self):
        a, b, c, d, e = (letter * 32 for letter in "abcde")
        tree = {0: listing(folder(a, "无上神帝"), folder(b, "一念永恒"), folder(e, "资源"), share={"title": "国漫合集"}),
                b: listing(folder(c, "S03"), folder(d, "S04")), d: listing(video("01.mkv")),
                e: listing(video("01.mkv"))}
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
            self.assertEqual(self.find()["candidate"]["pdir_fid"], d)

    def test_deep_link_must_have_authentic_complete_path_and_preserves_anonymous_names(self):
        self.task["taskname"] = "诛仙(2022)"
        fid = "b" * 32
        row = {**self.row, "taskname": "诛仙 第四季", "shareurl": self.row["shareurl"] + "#/list/share/" + fid}
        for path, expected in (([], False), ([folder("c" * 32, "诛仙")], False),
                               ([folder(fid, "诛-6784648")], True)):
            def read(_p, _t, location, **_kw):
                return (listing(video("17 4K.mp4"), share={"title": "诛-6784648"}, full_path=path)
                        if location == fid else listing(folder(fid, "诛-6784648")))
            with self.subTest(path=path), patch.object(self.q, "get_detail", side_effect=read) as fetch:
                self.assertEqual(self.find([row])["success"], expected)
                self.assertEqual(fetch.call_args_list[0].kwargs["fetch_share_full_path"], 1)

    def test_sibling_season_dirs_work_with_only_an_introduction_for_the_title(self):
        old, wanted = "b" * 32, "c" * 32
        tree = {0: listing(folder(old, "第三季"), folder(wanted, "第四季")), wanted: listing(video("001.mp4"))}
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
            self.assertEqual(self.find()["candidate"]["pdir_fid"], wanted)

    def test_nonmatching_description_does_not_request_token(self):
        result = self.find([{**self.row, "taskname": "其他作品"}])
        self.assertFalse(result["success"])
        self.token.assert_not_called()

    def test_empty_images_and_subtitles_without_video_skip_to_next_share(self):
        non_video = listing(video("广告.png"), video("01.srt", "subtitle"))
        with patch.object(self.q, "get_detail", side_effect=[non_video, listing(video())]):
            result = self.find([self.row, {**self.row, "shareurl": "https://pan.quark.cn/s/nextshare1234"}])
        self.assertIn("nextshare", result["candidate"]["shareurl"])

    def test_deeper_video_wins_over_parent_video_but_empty_child_does_not(self):
        leaf = "c" * 32
        for children, expected in ((listing(video()), leaf), (listing(video("poster.jpg")), 0)):
            with patch.object(self.q, "get_detail", side_effect=[listing(video(), folder(leaf)), children]):
                self.assertEqual(self.find()["candidate"]["pdir_fid"], expected)

    def test_parallel_leaf_without_missing_episode_does_not_hide_another(self):
        a, b = "a" * 32, "b" * 32
        with patch.object(self.q, "get_detail", side_effect=[listing(folder(a), folder(b)),
                          listing(video("S04E01.mp4", "one")), listing(video("S04E02.mp4", "two"))]):
            result = self.find(required_episodes={2})
        self.assertEqual(result["candidate"]["pdir_fid"], b)
        self.assertEqual(result["candidate"]["episode_fids"], {"two": 2})

    def test_rename_season_is_used_only_for_episode_numbers(self):
        self.assertEqual(qas._resource_episode_number(self.task, "S04E20_4K.mp4"), 20)
        self.assertIsNone(qas._resource_episode_number({**self.task, "taskname": "一念永恒 第二季"}, "S04E20.mp4"))

    def test_incomplete_subtree_never_falls_back_to_parent(self):
        with patch.object(self.q, "get_detail", side_effect=[listing(video(), folder("a" * 32)),
                          {"status": 503, "code": 1, "message": "temporary"}]):
            result = self.find()
        self.assertFalse(result["success"])
        self.assertTrue(result["validation_limited"])

    def test_cycle_and_deep_nesting_are_bounded(self):
        with patch.object(self.q, "get_detail", return_value=listing(folder("a" * 32))) as fetch:
            self.assertFalse(self.find()["success"])
        self.assertEqual(fetch.call_count, 2)
        def nested(_p, _t, fid, **kwargs):
            return listing(folder(str(int(str(fid)) + 1).zfill(32)))
        with patch.object(self.q, "get_detail", side_effect=nested) as fetch:
            result = self.find()
        self.assertFalse(result["success"])
        self.assertTrue(result["validation_limited"])
        self.assertLessEqual(fetch.call_count, 13)

    def test_deleted_task_can_reuse_history_leaf_with_matching_server_path(self):
        with tempfile.TemporaryDirectory() as directory:
            self.q.resource_history_path = os.path.join(directory, "history.json")
            leaf = "b" * 32
            named = folder(leaf, "一念永恒")
            with patch.object(self.q, "get_detail", side_effect=[listing(named), listing(video())]):
                self.assertTrue(self.find()["success"])
            with patch.object(self.q, "get_detail", side_effect=[listing(video(), full_path=[named]), listing(named)]) as fetch, \
                    patch("resource_search.search_resources", side_effect=AssertionError("history should suffice")):
                result = self.q.find_valid_resource(self.task, {})
            self.assertTrue(result["success"])
            self.assertEqual(fetch.call_args_list[0].args[2], leaf)

    def test_history_taskname_alone_cannot_validate_neutral_folder_but_same_live_url_can(self):
        row = {"taskname": self.task["taskname"], "shareurl": self.row["shareurl"]}
        for hits in ([], [self.row]):
            with self.subTest(hits=len(hits)), patch.object(qas.Config, "resource_history", return_value=[row]), \
                    patch.object(self.q, "get_detail", return_value=listing(video("01.mkv"))), \
                    patch("resource_search.search_resources", return_value={"success": True, "data": hits}) as lookup, \
                    patch("resource_search.search_web_resources", return_value={"success": True, "data": []}):
                result = self.q.find_valid_resource(self.task, {})
                self.assertTrue(lookup.called)
                self.assertEqual(result["success"], bool(hits))

    def test_mixed_share_cannot_lend_its_title_to_anonymous_siblings_for_gap_repair(self):
        a, b, c = ("a" * 32, "b" * 32, "c" * 32)
        unknown = folder(c, "4K")
        tree = {0: listing(folder(a, "一念永恒"), folder(b, "其他作品"), unknown, share={"title": "一念永恒"}),
                a: listing(video("01.mkv")), c: listing(video("02.mkv"), share={"title": "一念永恒"}, full_path=[unknown])}
        for fragment in ("", "#/list/share/" + c):
            row = {**self.row, "shareurl": self.row["shareurl"] + fragment}
            with self.subTest(fragment=fragment), patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
                self.assertFalse(self.find([row], required_episodes={2})["success"])

    def test_post_from_another_leaf_cannot_authorize_neutral_history_folder(self):
        root, a, b = self.row["shareurl"], "a" * 32, "b" * 32
        leaf = folder(a, "4K")
        url = root + "#/list/share/" + a
        tree = {0: listing(leaf), a: listing(video("01.mkv"), full_path=[leaf])}
        for post_leaf in (a, b):
            row = {"taskname": self.task["taskname"], "shareurl": url, "source_post": {
                "title": "一念永恒", "page_url": "https://meijusou.com/post/abc123",
                "shareurl": root + "#/list/share/" + post_leaf}}
            with self.subTest(post_leaf=post_leaf), patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
                result = self.q._find_described_video_resource(self.task, [row], set(), [], set(), 5, None, from_history=True)
                self.assertEqual(result["success"], post_leaf == a)

    def test_history_filename_evidence_requires_every_video_to_match_work_configured_season_and_year(self):
        row = {"taskname": self.task["taskname"], "shareurl": self.row["shareurl"]}
        correct = "一念永恒 S04E01 (2020).mkv"
        for other, expected in (("一念永恒 S04E02 (2020).mkv", True), ("02.mkv", False),
                                ("其他作品 S04E02 (2020).mkv", False), ("一念永恒 S03E02 (2020).mkv", False),
                                ("一念永恒 S04E02 (2021).mkv", False), ("一念永恒 S04E02.mkv", False)):
            with self.subTest(other=other), patch.object(self.q, "get_detail", return_value=listing(video(correct), video(other))):
                result = self.q._find_described_video_resource(self.task, [row], set(), [], set(), 5, None, from_history=True)
                self.assertEqual(result["success"], expected)

    def test_api_errors_are_distinct_and_never_echo_secrets(self):
        for response, expected in (({"status": 400, "code": 41001, "message": "分享已取消 SECRET"}, "明确取消"),
                                   ({"status": 401, "message": "SECRET"}, "认证失败"),
                                   ({"status": 429, "message": "SECRET"}, "限流"),
                                   ({"status": 400, "message": "提取码错误 SECRET"}, "提取码"),
                                   ({"status": 503, "message": "request error SECRET"}, "网络请求失败")):
            result = qas.share_validation_error(response)
            self.assertIn(expected, result)
            self.assertNotIn("SECRET", result)


class ShareTokenProtocolTests(unittest.TestCase):
    def test_html_rate_limit_is_not_a_retryable_directory_error(self):
        response = Mock(status_code=429)
        with patch.object(qas.Quark, "_send_request", return_value=response):
            self.assertEqual(qas.Quark().get_detail("fixture", "opaque", 0), {"code": 1, "status": 429})
        response.json.assert_not_called()

    def test_second_listing_page_without_metadata_preserves_first_page_ancestry(self):
        q, parent = qas.Quark(), folder("f" * 32, "无上神帝")
        first = {**listing(video("01.mkv"), full_path=[parent], share={"title": "国漫"}), "metadata": {"_total": 2}}
        second = {**listing(video("02.mkv")), "metadata": {"_total": 2}}
        with patch.object(q, "_send_request", side_effect=[Mock(json=Mock(return_value=row)) for row in (first, second)]):
            result = q.get_detail("share", "token", parent["fid"], _fetch_share=1, fetch_share_full_path=1)
        self.assertTrue(result["data"]["listing_complete"])
        self.assertEqual(result["data"]["full_path"], [parent])
        self.assertEqual(result["data"]["share"], {"title": "国漫"})

    def test_http_error_and_non_json_are_not_successful_tokens(self):
        q = qas.Quark()
        for status, payload in ((403, {"status": 200, "data": {"stoken": "SECRET"}}), (502, None)):
            response = Mock(status_code=status)
            if payload is None:
                response.json.side_effect = ValueError("private body")
            else:
                response.json.return_value = payload
            with patch.object(q, "_send_request", return_value=response):
                result = q.get_stoken("abcdef")
            self.assertEqual(result["status"], status)
            self.assertEqual(result["http_status"], status)

    def test_unexpected_token_data_does_not_crash_candidate_validation(self):
        response = Mock(status_code=200)
        response.json.return_value = {"status": 200, "data": ["SECRET"]}
        with patch.object(qas.Quark, "_send_request", return_value=response):
            result = qas.Quark().get_stoken("abcdef")
        self.assertIsNone(result["data"])
