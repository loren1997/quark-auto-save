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
                    {"taskname": "A Will Eternal (2026)"}):
            self.assertTrue(qas.resource_description_matches(self.task, row, ["A Will Eternal"]))
        for row in ({"taskname": "念永恒"}, {"content": "其他作品 第4季"}, {"content": "简介\n#国漫 #一念永恒"}, {"content": ""}):
            self.assertFalse(qas.resource_description_matches(self.task, row, []))

    def test_description_contains_title_with_number_promotion_and_hidden_spacing(self):
        for content in ("🔥一念永恒4（2026）国漫·更20集·4K臻彩MAX",
                        "资源推荐：一念永恒全集持续更新，点击获取资源",
                        "【一念\u200b永恒】夸克网盘", "今天分享《一念永恆》第四季"):
            with self.subTest(content=content):
                self.assertTrue(qas.resource_description_matches(self.task, {"taskname": content}, []))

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

    def test_only_post_title_identifies_work_before_reading_a_misnamed_share(self):
        self.task.update(taskname="诛仙(2022)", replace="{TASKNAME}.S04E{E}.{EXT}")
        fid = "b" * 32
        inner = folder(fid, "W 嘸仩鉮渧 [更新至662集]")
        label = "Z【随机目录】"
        correct = {**self.row, "taskname": "诛仙 第四季"}
        wrong = {**self.row, "taskname": "无上神帝 (2020)", "content": "剧情简介：诛仙。推荐：诛仙",
                 "shareurl": "https://pan.quark.cn/s/wrongpost123"}
        for fragment in ("", "#/list/share/" + fid):
            def read(_p, _t, location, **kw):
                if str(location) == "0":
                    return listing(inner, share={"title": label})
                return listing(video("另外的名字 S04E18.mp4"), share={"title": label}, full_path=[inner])
            with self.subTest(fragment=fragment), patch.object(self.q, "get_detail", side_effect=read):
                self.token.reset_mock()
                result = self.find([wrong, {**correct, "shareurl": correct["shareurl"] + fragment}])
                self.assertTrue(result["success"])
                self.assertEqual(result["candidate"]["pdir_fid"], fid)
                self.token.assert_called_once_with("abcdef123456", "abcd")
        self.assertEqual(qas._last_video_episode(self.task, [video("另外的名字 S04E18.mp4")]), 18)
        self.assertIsNone(qas._resource_episode_number(self.task, "另外的名字 S04E18.mp4"))

    def test_target_season_is_preferred_among_siblings_without_comparing_folder_work_names(self):
        a, b, c, d, e = (letter * 32 for letter in "abcde")
        tree = {0: listing(folder(a, "甲"), folder(b, "乙"), folder(e, "资源"), share={"title": "发布者代号"}),
                a: listing(video("cover.png")), b: listing(folder(c, "S03"), folder(d, "S04")),
                d: listing(video("01.mkv")), e: listing(video("01.mkv"))}
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
            self.assertEqual(self.find()["candidate"]["pdir_fid"], d)

    def test_subscription_rejects_wrong_season_directory_and_deep_link(self):
        task = dict(self.task, taskname="北派笔记 第 2 季", resource_id="tvmaze:99:s2",
                    replace="{TASKNAME}.S02E{E}.{EXT}")
        first, second = "a" * 32, "b" * 32
        tree = {0: listing(folder(first, "第 1 季")),
                first: listing(video("01.mkv"), full_path=[folder(first, "第 1 季")]),
                second: listing(video("30.mkv"), full_path=[folder(second, "第 2 季")])}
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
            def selected(parent):
                return [fid for fid, _ in self.q._video_leaf_folders("fixture", "opaque", parent, {}, task)]
            self.assertEqual(selected(0), [])
            self.assertEqual(selected(first), [])
            tree[0] = listing(folder(first, "第 1 季"), folder(second, "第 2 季"))
            self.assertEqual(selected(0), [second])
            self.assertEqual(selected(second), [second])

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

    def archive_layout(self):
        parent, archive = folder("a" * 32, "剧集"), folder("b" * 32, "149-180")
        task = dict(self.task, taskname="斗罗大陆Ⅱ绝世唐门 (2026)", savepath="/cartoon",
                    replace="{TASKNAME}.S01E{E}.{EXT}", pattern=r"(?i)^.*(?:4K|2160p).*\.(mp4|mkv)$",
                    update_subdir=r".*\.(mp4|mkv|mov|avi|flv|wmv)$", startfid=archive["fid"])
        root = self.row["shareurl"] + "#/list/share/"
        task["shareurl"] = root + archive["fid"]
        def media(name, fid):
            return dict(video(name, fid), share_fid_token="token-" + fid)
        tree = {
            parent["fid"]: listing(archive, folder("c" * 32, "其他作品"),
                media("S02E181.2023.2160p.WEB-DL.H265.DDP2.0.mkv", "181"),
                media("S02E182.2023.2160p.WEB-DL.H.265.DDP2.0.mkv", "182"), full_path=[parent]),
            archive["fid"]: listing(media("S02E180.4K.mkv", "180"), media("S02E180.zh.srt", "subtitle"),
                media("S01E178.4K.mkv", "foreign-season"), media("S02E183.4K.mkv", "outside"),
                media("S02E175.zh.srt", "orphan"), media("archive.7z", "limit"), media("149.4K.mkv", "149"),
                folder("d" * 32, "推荐作品"), full_path=[parent, archive])
        }
        return task, parent["fid"], archive["fid"], root, tree

    def test_new_episodes_in_parent_and_old_deep_link_rank_by_same_share_progress(self):
        task, parent, archive, root, tree = self.archive_layout()
        child_row = dict(self.row, taskname="斗罗大陆Ⅱ绝世唐门", shareurl=root + archive, datetime="2026-12-04")
        parent_row = dict(child_row, shareurl=root + parent, datetime="2026-12-03")
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]) as read:
            result = self.q._find_described_video_resource(task, [child_row, parent_row], set(), [], set(),
                                                          8, None, latest=True)
            self.assertEqual(result["candidate"]["shareurl"], root + parent)
            self.assertIn("最高可确认第 182 集", self.logs.getvalue())
            self.assertEqual({call.args[2] for call in read.call_args_list}, {parent, archive})
            gap = self.q._find_described_video_resource(task, [parent_row], set(), [], set(), 8, {180, 182})
            self.assertEqual(gap["candidate"]["episode_fids"], {"180": 180, "182": 182})

    def test_archive_scope_saves_parent_and_confirmed_archive_media_again_after_recheck(self):
        task, parent, archive, _, tree = self.archive_layout()
        self.q.savepath_fid["/cartoon"] = "destination"
        for options in ({}, {"direct_only": True}, {"check_current": True}):
            saved = []
            def save(fids, *_):
                saved.extend(fids)
                return {"code": 0, "data": {"task_id": fids}}
            with self.subTest(options=options), \
                    patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]), \
                    patch.object(self.q, "ls_dir", return_value=listing()), \
                    patch.object(self.q, "save_file", side_effect=save), \
                    patch.object(self.q, "query_task", side_effect=lambda ids: {"code": 0, "data": {"save_as": {
                        "save_as_top_fids": ["saved-" + fid for fid in ids]}}}):
                files = self.q.dir_check_and_save(task, "share", "token", parent, **options)
                self.assertEqual(set(saved), {"181", "182", "180", "149", "subtitle"})
                renamed = {node.data["file_name_re"] for node in files.children(files.root)}
                self.assertIn(task["taskname"] + ".S01E182.mkv", renamed)
        for options, expected in (({"update_subdir": "^4K$"}, {"181", "182"}),
                                  ({"startfid": "limit"}, {"181", "182", "180", "subtitle"})):
            with self.subTest(options=options), patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
                state = self.q._scan_share_media(dict(task, **options), "share", "token", parent, direct_only=True)
                self.assertEqual({f["fid"] for _, _, items in state["directories"] for f in items}, expected)

    def test_ambiguous_parent_source_season_cannot_authorize_archive_and_unrelated_files(self):
        task, parent, archive, _, tree = self.archive_layout()
        tree[parent]["data"]["list"].append(video("S03E178.4K.mkv"))
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]) as read:
            state = self.q._scan_share_media(task, "share", "token", parent, direct_only=True)
            self.assertFalse(state["complete"])
            self.assertEqual(state["directories"], [])
            self.assertEqual([call.args[2] for call in read.call_args_list], [parent])

    def test_manually_selected_non_archive_folder_filter_is_preserved(self):
        task, parent, _, _, tree = self.archive_layout()
        task["update_subdir"] = "^特别篇$"
        special = "e" * 32
        tree[parent]["data"]["list"].append(folder(special, "特别篇"))
        tree.update({special: listing(video("特别篇.mkv", "special")), "c" * 32: listing(), "d" * 32: listing()})
        with patch.object(self.q, "get_detail", side_effect=lambda _p, _s, fid, **kw: tree[fid]):
            state = self.q._scan_share_media(task, "share", "token", parent)
        selected = {item["fid"] for _, _, items in state["directories"] for item in items if qas.is_media_file(item)}
        self.assertEqual(selected, {"181", "182", "special"})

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

    def test_title_bound_deep_link_only_reads_its_branch_for_gap_repair(self):
        leaf = "c" * 32
        row = {**self.row, "shareurl": self.row["shareurl"] + "#/list/share/" + leaf}
        with patch.object(self.q, "get_detail", return_value=listing(
                video("发布者代称 S04E02.mkv", "ep2"), video("发布者代称 S04E03.mkv", "ep3"),
                full_path=[folder(leaf, "发布者代称")])) as read:
            result = self.find([row], required_episodes={2})
            self.assertTrue(result["success"])
            self.assertEqual(result["candidate"]["episode_fids"], {"ep2": 2})
            self.assertEqual([call.args[2] for call in read.call_args_list], [leaf])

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

    def test_history_without_post_cannot_gain_title_evidence_from_video_names(self):
        row = {"taskname": self.task["taskname"], "shareurl": self.row["shareurl"]}
        with patch.object(self.q, "get_detail") as detail:
            result = self.q._find_described_video_resource(self.task, [row], set(), [], set(), 5, None, from_history=True)
            self.assertFalse(result["success"])
            detail.assert_not_called()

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
