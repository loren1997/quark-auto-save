import contextlib
import io
import unittest
from unittest.mock import Mock, call, patch

import quark_auto_save as qas


def reply(data, status=200):
    return Mock(status_code=status, json=Mock(return_value=data))


def page(fids, total, **extra):
    files = [{"fid": fid, "file_name": f"{fid}.mkv"} for fid in fids]
    return reply({"code": 0, "metadata": {"_total": total}, "data": {"list": files, **extra}})


class QuarkDirRetryTests(unittest.TestCase):
    def setUp(self):
        self.account = qas.Quark()
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.sleep = self.enterContext(patch.object(qas.time, "sleep"))
        self.send = self.enterContext(patch.object(qas.requests, "request"))

    def test_large_directory_retries_only_interrupted_page(self):
        pages = []

        def read(method, url, *, params, **kwargs):
            self.assertEqual(method, "GET")
            self.assertEqual(params["_fetch_full_path"], 1)
            number = params["_page"]
            pages.append(number)
            if number == 48:
                if pages.count(number) == 1:
                    raise qas.requests.Timeout("private-timeout")
                if pages.count(number) == 2:
                    return Mock(status_code=502, json=Mock(side_effect=ValueError("private-body")))
            start = (number - 1) * 50 + 1
            return page(range(start, min(start + 50, 2407)), 2406)

        self.send.side_effect = read
        result = self.account.ls_dir("private-dir", fetch_full_path=1)
        self.assertEqual([item["fid"] for item in result["data"]["list"]], list(range(1, 2407)))
        self.assertEqual(pages, [*range(1, 49), 48, 48, 49])
        self.assertEqual(self.sleep.call_args_list, [call(0.5), call(1)])
        self.assertIn("第 48 页", self.output.getvalue())
        self.assertIn("HTTP=502", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        self.assertNotIn("未完成", self.output.getvalue())

    def test_retry_budget_is_shared_across_pages(self):
        self.send.side_effect = [response for n in range(5) for response in (
            reply({"code": 2, "status": 503}), page(range(n * 50 + 1, n * 50 + 51), 250))]
        result = self.account.ls_dir("dest")
        self.assertEqual(self.send.call_count, 9)
        self.assertNotIn("data", result)
        self.assertIn("未完成：第 5 页", self.output.getvalue())

    def test_changed_total_or_duplicate_restarts_once_with_fresh_entries(self):
        for changed in (page([51], 52), page(["50"], 51), page([], 51)):
            with self.subTest(changed=changed):
                self.send.reset_mock()
                self.send.side_effect = [page(range(1, 51), 51), changed,
                                         page(range(101, 151), 51), page([151], 51)]
                result = self.account.ls_dir("dest")
                self.assertEqual([c.kwargs["params"]["_page"] for c in self.send.call_args_list], [1, 2, 1, 2])
                self.assertEqual([item["fid"] for item in result["data"]["list"]], list(range(101, 152)))

    def test_no_partial_listing_on_repeated_change_or_truncation(self):
        for responses in ([page(range(1, 51), 51), page([50], 51)] * 2,
                          [page([1], 1, truncated=True)], [page([], 0, listing_complete=False)]):
            self.send.side_effect = responses
            result = self.account.ls_dir("dest")
            self.assertNotEqual(result["code"], 0)
            self.assertNotIn("data", result)

    def test_access_denial_is_not_retried_and_diagnostics_are_safe(self):
        for error in (reply({"status": 401, "code": 31001, "message": "private"}),
                      reply({"status": 500, "code": 1, "message": "登录过期 private"}),
                      reply({"status": 429, "code": "private"}),
                      Mock(status_code=403, json=Mock(side_effect=ValueError("private"))),
                      reply({"status": 200, "code": 47001, "message": "private"})):
            self.send.reset_mock()
            self.send.return_value = error
            result = self.account.ls_dir("private")
            self.assertNotEqual(result["code"], 0)
            self.assertNotIn("private", str(result))
            self.assertEqual(self.send.call_count, 1)
        self.sleep.assert_not_called()
        self.assertIn("状态=401，错误码=31001", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())

    def test_destination_failure_stops_task_before_rename_and_repair(self):
        self.enterContext(patch.object(qas, "CONFIG_DATA", {}))
        self.enterContext(patch.object(self.account, "get_stoken", return_value={"status": 200, "data": {"stoken": "s"}}))
        video = {"fid": "source", "file_name": "108.mp4", "dir": False, "share_fid_token": "test"}
        detail = self.enterContext(patch.object(self.account, "get_detail"))
        replacement = {"pwd_id": "other", "pdir_fid": "other-dir", "stoken": "s"}
        repair = self.enterContext(patch.object(self.account, "repair_share", return_value=replacement))
        blocked = [self.enterContext(patch.object(self.account, method))
                   for method in ("do_rename", "repair_episode_gaps", "save_file", "delete")]
        self.account.savepath_fid = {"/cartoon": "dest"}
        self.send.return_value = reply({"code": 1, "status": 503})
        for mode in ("original", "normal", "replacement"):
            with self.subTest(mode=mode):
                task = {"taskname": "测试剧", "shareurl": "https://pan.quark.cn/s/source",
                        "savepath": "/cartoon", "pattern": qas.MEDIA_PATTERN, "replace": ""}
                latest = {}
                detail.side_effect = ([{"code": 0, "data": {"list": []}}] if mode == "replacement" else []) + [
                    {"code": 0, "data": {"list": [video]}}]
                self.assertIsNone(self.account.do_save_task(task, original_only=mode == "original", manual_latest=latest))
                self.assertFalse(latest)
                for operation in blocked:
                    operation.assert_not_called()
        repair.assert_called_once()
        self.assertEqual(self.output.getvalue().count("转存未完成：无法读取保存目录"), 3)
        self.assertNotIn("没有新的转存任务", self.output.getvalue())

    def test_original_mode_leaves_pending_downloads_alone_on_directory_failure(self):
        task = {"taskname": "测试剧", "shareurl": "https://pan.quark.cn/s/source", "savepath": "/cartoon",
                "pattern": qas.MEDIA_PATTERN, "replace": "", "aria2_pending": {"old": "/cartoon/107.mp4"},
                "addition": {"aria2": {"auto_download": True}}}
        plugin = Mock(spec=["is_active", "run"], is_active=True)
        self.enterContext(patch.object(qas, "CONFIG_DATA", {}))
        self.enterContext(patch.object(qas.Config, "load_plugins", return_value=({"aria2": plugin}, {}, {})))
        self.enterContext(patch.object(self.account, "update_savepath_fid"))
        self.enterContext(patch.object(self.account, "get_stoken", return_value={"status": 200, "data": {"stoken": "s"}}))
        self.enterContext(patch.object(self.account, "get_detail", return_value={"code": 0, "data": {"list": [
            {"fid": "source", "file_name": "108.mp4", "dir": False, "share_fid_token": "test"}]}}))
        self.enterContext(patch.object(self.account, "get_fids", return_value=[]))
        self.enterContext(patch.object(self.account, "mkdir", return_value={"code": 403}))
        self.send.return_value = reply({"code": 1, "status": 401})
        for paths in ({}, {"/cartoon": "dest"}):
            self.account.savepath_fid = paths
            qas.do_save(self.account, [task], original_only=True)
            plugin.run.assert_not_called()
            self.assertEqual(task["aria2_pending"], {"old": "/cartoon/107.mp4"})
        self.assertIn("转存未完成：无法创建媒体目录", self.output.getvalue())
        self.assertIn("转存未完成：无法读取保存目录", self.output.getvalue())
