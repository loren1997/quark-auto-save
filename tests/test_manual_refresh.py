import contextlib
from copy import deepcopy
import io
import unittest
from unittest.mock import patch

import requests
from treelib import Tree

import quark_auto_save as qas
from resource_search import candidate_timestamp


class ManualRefreshTests(unittest.TestCase):
    def setUp(self):
        self.account = qas.Quark()
        self.task = {"taskname": "测试作品", "shareurl": "https://pan.quark.cn/s/original1234",
                     "savepath": "/cartoon", "pattern": r".*\.mkv$", "replace": "{TASKNAME} S04E{E}.{EXT}",
                     "startfid": "old-boundary", "auto_repair": False,
                     "addition": {"aria2": {"auto_download": True}}}
        self.candidate = {"shareurl": "https://pan.quark.cn/s/replacement1", "pwd_id": "replacement1",
                          "pdir_fid": "0", "stoken": "verified-token", "source": "fixture"}
        self.token = {"status": 200, "code": 0, "data": {"stoken": "original-token"}}
        self.tree = Tree()
        self.tree.create_node("/cartoon", "root")
        self.output = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.output))
        self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network")))
        self.stack.enter_context(patch.object(qas, "CONFIG_DATA", {"auto_repair": False}))
        self.stack.enter_context(patch.object(qas, "add_notify"))
        self.stack.enter_context(patch.object(self.account, "do_rename"))
        self.stack.enter_context(patch.object(self.account, "repair_episode_gaps"))
        self.transfer = self.stack.enter_context(patch.object(self.account, "dir_check_and_save", return_value=self.tree))

    def test_manual_valid_original_is_replaced_before_transfer_even_when_auto_repair_disabled(self):
        before = deepcopy(self.task)
        with patch.object(self.account, "find_valid_resource", return_value={"success": True, "candidate": self.candidate}) as find, \
                patch.object(self.account, "get_stoken") as token:
            self.account.do_save_task(self.task, latest=True)
        find.assert_called_once_with(self.task, qas.CONFIG_DATA, latest=True)
        token.assert_not_called()
        self.assertEqual(self.transfer.call_args.args[1:4], ("replacement1", "verified-token", 0))
        self.assertEqual(self.task["shareurl"], self.candidate["shareurl"])
        self.assertNotIn("startfid", self.task)
        for field in ("pattern", "replace", "savepath", "addition", "auto_repair"):
            self.assertEqual(self.task[field], before[field])

    def test_missing_or_failed_latest_search_retains_original_and_runs_it(self):
        for outcome in ({"success": False, "error": "未找到"}, requests.Timeout("private-error")):
            with self.subTest(outcome=type(outcome).__name__):
                before = deepcopy(self.task)
                with patch.object(self.account, "find_valid_resource", return_value=outcome,
                                  side_effect=outcome if isinstance(outcome, Exception) else None) as find, \
                        patch.object(self.account, "get_stoken", return_value=self.token):
                    self.account.do_save_task(self.task, latest=True)
                find.assert_called_once()
                self.assertEqual(self.task, before)
                self.assertEqual(self.transfer.call_args.args[1:4], ("original1234", "original-token", 0))
        self.assertNotIn("private-error", self.output.getvalue())

    def test_failed_search_and_expired_original_do_not_trigger_second_search(self):
        with patch.object(self.account, "find_valid_resource", return_value={"success": False, "error": "未找到"}) as find, \
                patch.object(self.account, "get_stoken", return_value={"status": 404, "code": 41012, "message": "分享已取消"}):
            self.account.do_save_task(self.task, latest=True)
        find.assert_called_once()
        self.transfer.assert_not_called()
        self.assertEqual(self.task["shareurl"], "https://pan.quark.cn/s/original1234")

    def test_rediscovered_current_link_keeps_file_boundary_and_history(self):
        candidate = {**self.candidate, "shareurl": self.task["shareurl"], "pwd_id": "original1234"}
        before = deepcopy(self.task)
        with patch.object(self.account, "find_valid_resource", return_value={"success": True, "candidate": candidate}):
            self.account.do_save_task(self.task, latest=True)
        self.assertEqual(self.task, before)

    def test_direct_save_without_latest_uses_valid_original(self):
        with patch.object(self.account, "find_valid_resource") as find, \
                patch.object(self.account, "get_stoken", return_value=self.token):
            self.account.do_save_task(self.task)
        find.assert_not_called()
        self.assertEqual(self.transfer.call_args.args[1], "original1234")

    def row(self, share, date):
        return {"taskname": self.task["taskname"], "shareurl": f"https://pan.quark.cn/s/{share}", "datetime": date}

    def search_setup(self, index, web=None, archive=None):
        empty = {"success": True, "data": [], "errors": []}
        indexed = self.stack.enter_context(patch("resource_search.search_resources", return_value={**empty, "data": index}))
        webpage = self.stack.enter_context(patch("resource_search.search_web_resources", return_value={**empty, "data": web or []}))
        telegram = self.stack.enter_context(patch("resource_search.search_telegram_resources",
                                                side_effect=archive or [{**empty, "partial": False}]))
        self.stack.enter_context(patch.object(qas.Config, "resource_history", return_value=[self.row("historyshare", "2030-01-01")]))
        self.stack.enter_context(patch.object(qas.Config, "remember_resources"))
        self.stack.enter_context(patch.object(self.account, "_video_leaf_folders", return_value=[("0", [{"fid": "v", "file_name": "01.mkv"}])]))
        return indexed, webpage, telegram

    def test_fresh_sources_sorted_together_newest_invalid_skipped_without_history_shortcut(self):
        index, web, _ = self.search_setup([self.row("olderindex12", "2026-11-20T10:00:00Z")],
                                        [self.row("invalidnew12", "2026-11-22T10:00:00Z"),
                                         self.row("validnew1234", "2026-11-21T10:00:00Z")])
        def token(share, passcode):
            return {"status": 404, "code": 41012} if share == "invalidnew12" else self.token
        with patch.object(self.account, "get_stoken", side_effect=token) as tokens:
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "validnew1234")
        self.assertEqual([call.args[0] for call in tokens.call_args_list],
                         ["invalidnew12", "validnew1234", "olderindex12"])
        self.assertTrue(all(call.kwargs["refresh"] for call in index.call_args_list + web.call_args_list))

    def test_latest_search_allows_current_and_previously_used_share_from_fresh_index(self):
        self.search_setup([self.row("original1234", "2026-11-22")])
        self.task["repair_history"] = [{"from_id": "original1234"}]
        with patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "original1234")

    def test_latest_run_skips_body_only_hits_and_accepts_post_despite_unrelated_folder_name(self):
        self.task.update(taskname="诛仙(2022)", shareurl="https://pan.quark.cn/s/foreignshare")
        hits = [
            {**self.row("firstresult1", "2026-12-02"), "taskname": "无上神帝 (2020)", "content": "推荐：诛仙"},
            {**self.row("foreignshare", "2026-12-01"), "taskname": "无上神帝", "content": "#诛仙"},
            {**self.row("correctshare", "2026-11-29"), "taskname": "诛仙 第4季 (2026)"},
        ]
        folder = "a" * 32

        def listing(share, token, fid, **kwargs):
            if fid == folder:
                files = [{"fid": "v", "file_name": "17 4K.mp4", "dir": False}]
            else:
                label = "发布者内部目录"
                files = [{"fid": folder, "file_name": label, "dir": True}]
            return {"code": 0, "data": {"list": files}}

        with patch("resource_search.search_telegram_resources",
                   return_value={"success": True, "data": hits, "partial": False}), \
                patch("resource_search.search_resources", return_value={"success": True, "data": []}), \
                patch("resource_search.search_web_resources", return_value={"success": True, "data": []}), \
                patch.object(qas, "CONFIG_DATA", {"source": {"telegram_web": {"enable": True}}}), \
                patch.object(qas.Config, "resource_history", return_value=[]), patch.object(qas.Config, "remember_resources"), \
                patch.object(self.account, "get_stoken", return_value=self.token) as tokens, \
                patch.object(self.account, "get_detail", side_effect=listing):
            self.account.do_save_task(self.task, latest=True)
        self.assertEqual([entry.args[0] for entry in tokens.call_args_list], ["correctshare"])
        self.assertEqual(self.task["shareurl"], "https://pan.quark.cn/s/correctshare#/list/share/" + folder)
        self.assertEqual(self.transfer.call_args.args[1:4], ("correctshare", "original-token", folder))

    def test_archive_refresh_only_first_page_and_timestamp_competes_with_other_sources(self):
        _, _, archive = self.search_setup([self.row("olderindex12", "2026-11-20")], archive=[
            {"success": True, "data": [self.row("olderarchive", "2026-11-19")], "partial": True},
            {"success": True, "data": [self.row("newarchive12", 1795305600)], "partial": False},
        ])
        with patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "newarchive12")
        self.assertTrue(archive.call_args_list[0].kwargs["refresh"])
        self.assertNotIn("refresh", archive.call_args_list[1].kwargs)

    def test_recency_handles_timezones_unix_milliseconds_and_unknown_dates(self):
        same = ["2026-11-22T08:00:00+08:00", "2026-11-22T00:00:00Z", "2026-11-22 08:00:00", 1795305600, 1795305600000]
        self.assertEqual(len({candidate_timestamp({"datetime": value}) for value in same}), 1)
        for value in (None, "unknown", {}, True, float("nan"), float("inf")):
            self.assertEqual(candidate_timestamp({"datetime": value}), 0)
        self.assertEqual(candidate_timestamp({"datetime": "2026-11-22"}),
                         candidate_timestamp({"datetime": "2026-11-21T16:00:00Z"}))

    def test_short_telegram_cooldown_resumes_once_with_task_season_and_no_refresh(self):
        cooldown = {"success": False, "code": "FLOOD_WAIT", "retry_after": 2,
                    "errors": [{"source": "Telegram归档", "message": "Telegram 查询限流，剩余 2 秒后自动重试"}]}
        _, _, archive = self.search_setup([], archive=[
            cooldown, {"success": True, "data": [self.row("foundafterwait", "2026-12-01")]}])
        with patch.object(qas.time, "sleep") as sleep, patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "foundafterwait")
        sleep.assert_called_once_with(2)
        first, resumed = archive.call_args_list
        self.assertEqual(first.args, resumed.args)
        self.assertTrue(first.kwargs["refresh"])
        self.assertNotIn("refresh", resumed.kwargs)
        self.assertEqual(resumed.kwargs["target_season"], 4)

    def test_long_telegram_cooldown_immediately_uses_other_sources(self):
        _, _, archive = self.search_setup([self.row("fromindex123", "2026-12-01")], archive=[
            {"success": False, "code": "FLOOD_WAIT", "retry_after": 110}])
        with patch.object(qas.time, "sleep") as sleep, patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "fromindex123")
        sleep.assert_not_called()
        archive.assert_called_once()

    def test_last_bot_reply_resumes_after_batch_timeout_with_a_bounded_extension(self):
        now, deadlines = [100], []
        def search(*args, **kwargs):
            deadlines.append(kwargs["deadline"])
            if len(deadlines) == 1:
                now[0] += 25
            elif len(deadlines) == 2:
                now[0] = deadlines[0]
            else:
                return {"success": True, "data": [self.row("fromlastreply", "2026-12-03")]}
            return {"success": True, "code": "BUDGET_EXHAUSTED", "partial": True, "pending_buttons": 1}
        _, _, archive = self.search_setup([], archive=search)
        with patch.object(qas.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "fromlastreply")
        self.assertEqual(deadlines, [175, 175, 195])
        self.assertFalse(any("refresh" in call.kwargs for call in archive.call_args_list[1:]))

    def test_unanswered_button_cannot_extend_the_search_repeatedly(self):
        now, deadlines = [100], []
        def search(*args, **kwargs):
            deadlines.append(kwargs["deadline"])
            now[0] = kwargs["deadline"]
            return {"success": True, "code": "BUDGET_EXHAUSTED", "partial": True, "pending_buttons": 1}
        self.search_setup([], archive=search)
        with patch.object(qas.time, "monotonic", side_effect=lambda: now[0]):
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertFalse(result["success"])
        self.assertFalse(result["search_complete"])
        self.assertEqual(deadlines, [175, 195])

    def test_other_works_do_not_fill_the_index_limit_before_a_matching_title(self):
        rows = [{**self.row(f"wrong{i:08d}", "2026-12-03"), "taskname": "无上神帝",
                 "content": "推荐：诛仙"} for i in range(55)]
        self.task["taskname"] = "诛仙"
        self.search_setup([*rows, self.row("correctlate1", "2026-12-02")])
        with patch.object(self.account, "get_stoken", return_value=self.token) as tokens:
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "correctlate1")
        self.assertNotIn(rows[0]["shareurl"].rsplit("/", 1)[-1], [call.args[0] for call in tokens.call_args_list])

    def test_irrelevant_bulk_links_do_not_hide_a_newer_later_batch(self):
        junk = [{**self.row(f"other{i:08d}", "2026-11-20"), "taskname": "其他短剧"} for i in range(80)]
        _, _, archive = self.search_setup([], archive=[
            {"success": True, "data": [self.row("original1234", "2026-11-19"), *junk[:39]], "partial": True},
            {"success": True, "data": junk[39:], "partial": True},
            {"success": True, "data": [self.row("newarchive12", 1795305600)], "partial": False},
        ])
        with patch.object(self.account, "get_stoken", return_value=self.token) as token:
            result = self.account.find_valid_resource(self.task, {"source": {"telegram_web": {"enable": True}}}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "newarchive12")
        self.assertEqual([call.args[0] for call in token.call_args_list], ["original1234", "newarchive12"])
        self.assertEqual(archive.call_count, 3)

    def test_later_verified_share_with_newer_episode_beats_reposted_current_link(self):
        self.task["taskname"] = "诛仙(2022)"
        expired = [self.row(f"gone{n:08d}", 200 + n) for n in range(13)]
        rows = [*expired, self.row("original1234", 190), self.row("replacement1", 180)]
        self.search_setup(rows + rows)
        def leaves(share, *args, **kwargs):
            episodes = [15, 16, 17] if share == "original1234" else [18]
            return [("0", [{"file_name": f"{n} 4K.mp4"} for n in episodes])]
        def token(share, code):
            return {"status": 404, "code": 41012} if share.startswith("gone") else self.token
        with patch.object(self.account, "get_stoken", side_effect=token) as tokens, \
                patch.object(self.account, "_video_leaf_folders", side_effect=leaves):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "replacement1")
        self.assertEqual(tokens.call_count, 15)
        self.assertIn("最高可确认第 18 集", self.output.getvalue())
        self.assertNotIn("original-token", self.output.getvalue())

    def test_current_absent_from_index_prevents_regression_only_with_verified_post_title(self):
        self.search_setup([self.row("replacement1", 190)])
        for identified, expected in [(True, "original1234"), (False, "replacement1")]:
            with self.subTest(identified=identified):
                def leaves(share, *args):
                    if share == "original1234":
                        self.assertTrue(identified)
                        return [(0, [{"file_name": "18.mkv"}])]
                    return [(0, [{"file_name": "17.mkv"}])]
                row = {"taskname": self.task["taskname"], "shareurl": self.task["shareurl"]}
                if identified:
                    row["title_receipt"] = qas._title_receipt(self.task, row["shareurl"])
                with patch.object(qas.Config, "resource_history", return_value=[row]), \
                        patch.object(self.account, "get_stoken", return_value=self.token), \
                        patch.object(self.account, "_video_leaf_folders", side_effect=leaves):
                    result = self.account.find_valid_resource(self.task, {}, latest=True)
                self.assertEqual(result["candidate"]["pwd_id"], expected)

    def test_latest_opaque_video_names_remain_eligible_by_post_time(self):
        self.search_setup([self.row("original1234", 180), self.row("replacement1", 190)])
        def leaves(share, *args, **kwargs):
            return [(0, [{"file_name": "opaque.mkv" if share == "replacement1" else "18.mkv"}])]
        with patch.object(self.account, "get_stoken", return_value=self.token), \
                patch.object(self.account, "_video_leaf_folders", side_effect=leaves):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "replacement1")

    def test_explicit_second_season_beats_unmarked_collection_with_more_episodes(self):
        self.task.update(taskname="第一序列 第二季 (2026)", replace="{TASKNAME}.S02E{E}.{EXT}")
        old = {**self.row("olderbox1234", 100), "taskname": "第一序列"}
        new = {**self.row("newseries123", 200), "taskname": "第一序列 第二季(2026) 4K 更新至03集"}
        def leaves(share, *args):
            name = "16.mp4" if share == "olderbox1234" else "03~第3话 副标题-4K WEB-2026-12-24.mp4"
            return [(0, [{"file_name": name}])]
        with patch.object(self.account, "get_stoken", return_value=self.token), \
                patch.object(self.account, "_video_leaf_folders", side_effect=leaves):
            for rows in ([old, new], [new, old], [old]):
                result = self.account._find_described_video_resource(
                    self.task, rows, set(), [], set(), 32, None, latest=True)
                self.assertEqual(result["candidate"]["pwd_id"], "newseries123" if new in rows else "olderbox1234")

    def test_duplicated_episode_prefix_and_title_must_agree(self):
        def number(name):
            return qas._resource_episode_number(self.task, name, title_matched=True)
        self.assertEqual(number("03-第3话 副标题-4K WEB-2026-12-24.mp4"), 3)
        self.assertEqual(number("03~第3话 副标题-4K WEB-2026-12-24.mp4"), 3)
        self.assertIsNone(number("02~第3话 合集.mp4"))
        self.assertIsNone(number("03-第4话 副标题-4K WEB-2026-12-24.mp4"))
        self.assertIsNone(number("03-第3话 至第5话 合集.mp4"))
        self.assertEqual(number("2026.S04E03.2160p.H264.AAC-Team.mp4"), 3)
        self.assertIsNone(number("2026.S01E03.2160p.H264.AAC-Team.mp4"))
        self.assertIsNone(number("2026.S04E03.2160p.H264.AAC.S04E04.mp4"))

    def test_unlisted_original_is_not_reported_as_newly_found_when_no_search_hit_validates(self):
        self.search_setup([self.row("invalidnew12", 190)])
        def token(share, code):
            return self.token if share == "original1234" else {"status": 404, "code": 41012}
        with patch.object(self.account, "get_stoken", side_effect=token):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertFalse(result["success"])

    def test_same_progress_without_any_dates_keeps_verified_current_directory(self):
        self.search_setup([self.row("replacement1", None)])
        record = {"taskname": self.task["taskname"], "shareurl": self.task["shareurl"],
                  "title_receipt": qas._title_receipt(self.task, self.task["shareurl"])}
        with patch.object(qas.Config, "resource_history", return_value=[record]), \
                patch.object(self.account, "get_stoken", return_value=self.token):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pwd_id"], "original1234")

    def test_latest_compares_equally_identified_sibling_editions_inside_one_share(self):
        self.task["taskname"] = "诛仙(2022)"
        self.search_setup([self.row("original1234", 190)])
        older, newer = "a" * 32, "b" * 32
        tree = {0: [{"fid": older, "file_name": "4K", "dir": True}, {"fid": newer, "file_name": "正片", "dir": True}],
                older: [{"fid": "v", "file_name": "17 4K.mp4"}], newer: [{"fid": "w", "file_name": "18 4K.mp4"}]}
        with patch.object(self.account, "get_stoken", return_value=self.token), \
                patch.object(self.account, "_video_leaf_folders", wraps=qas.Quark._video_leaf_folders.__get__(self.account)), \
                patch.object(self.account, "get_detail", side_effect=lambda share, token, fid, **kw: {"code": 0, "data": {"list": tree[fid]}}):
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(result["candidate"]["pdir_fid"], newer)

    def test_comparison_respects_verification_budget_and_reports_partial_result(self):
        self.search_setup([self.row("original1234", 300), *(self.row(f"next{n:08d}", 299 - n) for n in range(40))])
        with patch.object(self.account, "get_stoken", return_value=self.token) as tokens:
            result = self.account.find_valid_resource(self.task, {}, latest=True)
        self.assertEqual(tokens.call_count, 32)
        self.assertEqual(result["candidate"]["pwd_id"], "original1234")
        self.assertIn("仅覆盖已核验", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
