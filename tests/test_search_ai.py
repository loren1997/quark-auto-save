import copy
import json
import os
import unittest
from unittest.mock import patch

import requests

from app.sdk import search_ai


def reply(order, status=200):
    response = requests.Response()
    response.status_code = status
    content = json.dumps({"order": order})
    response._content = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
    response._content_consumed = True
    return response


class SearchAiTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, QAS_OPENROUTER_API_KEY=""))
        self.enterContext(patch.object(search_ai, "_cooldown_until", 0))
        self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("unexpected network")))
        self.post = self.enterContext(patch.object(search_ai.requests, "post", return_value=reply([1, 0])))
        self.settings = {"enable": True, "api_key": "test-dummy-key"}
        self.config = {"source": {"search_ai": self.settings}}
        self.rows = [{"taskname": "诛仙 第三季"}, {"taskname": "诛仙 第四季"}]

    def rank(self, query="诛仙", **kwargs):
        return search_ai.rerank(query, self.rows, self.config, **kwargs)

    def prompt(self):
        return json.loads(self.post.call_args.kwargs["json"]["messages"][1]["content"])

    def test_explicit_opt_in_and_secret_validation(self):
        for enabled in (False, None, "true", 1):
            self.settings["enable"] = enabled
            self.assertEqual(self.rank(), (self.rows, ""))
        self.settings["enable"] = True
        self.settings["api_key"] = "bad\r\nCookie: secret"
        self.assertEqual(search_ai.api_key(self.config), "")
        self.assertIn("未配置", self.rank()[1])
        self.settings.pop("api_key")
        self.assertIn("未配置", self.rank()[1])
        os.environ["QAS_OPENROUTER_API_KEY"] = "env-dummy-key"
        self.assertEqual(search_ai.api_key(self.config), "env-dummy-key")
        self.settings["api_key"] = "user-dummy-key"
        self.assertEqual(search_ai.api_key(self.config), "user-dummy-key")
        self.post.assert_not_called()

    def test_fewer_than_two_distinct_safe_titles_no_request(self):
        for rows in ([], self.rows[:1], self.rows[:1] * 2, [None, {"taskname": "123456789"}, self.rows[0]]):
            self.assertEqual(search_ai.rerank("作品", rows, self.config), (rows, ""))
        for query in ("", "https://example.test/secret", "＠account", None):
            self.assertEqual(self.rank(query), (self.rows, ""))
        self.post.assert_not_called()

    def test_only_first_lines_of_titles_and_query_leave_process(self):
        self.rows = [
            {"taskname": "无上神帝 HTTPＳ://pan.quark.cn/s/private", "content": "private text",
             "shareurl": "https://pan.quark.cn/s/private", "channel": "private", "datetime": 12345},
            {"taskname": "诛仙 第四季\nprivate body", "cookie": "private", "source": "private", "fid": "private"},
        ]
        before = copy.deepcopy(self.rows)
        ranked, status = self.rank("诛仙 提取码：private", season="S04")
        self.assertIn("2 项", status)
        self.assertEqual(self.rows, before)
        self.assertIs(ranked[0], self.rows[1])
        self.assertIs(ranked[1], self.rows[0])
        self.assertEqual(self.prompt(), {"query": "诛仙", "season": 4, "titles": ["无上神帝", "诛仙 第四季"]})
        args, kwargs = self.post.call_args
        self.assertEqual(args, ("https://openrouter.ai/api/v1/chat/completions",))
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer test-dummy-key"})
        self.assertEqual(kwargs["json"]["model"], "openrouter/free")
        self.assertEqual(kwargs["json"]["reasoning"], {"enabled": False})
        self.assertGreaterEqual(kwargs["json"]["max_tokens"], 512)
        self.assertNotIn("private", str(kwargs))
        self.assertNotIn("test-dummy-key", str(kwargs["json"]))
        self.assertTrue(kwargs["stream"])
        self.assertTrue(kwargs["verify"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertLessEqual(sum(kwargs["timeout"]), 10)

    def test_strip_sensitive_suffixes_and_never_serialize_untyped_season(self):
        for suffix in ("t.me/private", "＠private", "private@example.org", "提取码: private", "简介：private",
                       "Cookie: private", "access_token=private", "ＨＴＴＰＳ://private", "h\u200bttps://private",
                       "sk-or-v1-private", "&#10;private", "<br />private", "链接 private"):
            self.rows[0]["taskname"] = "另一部 " + suffix
            self.post.reset_mock()
            self.rank(season={"secret": "private"})
            self.post.assert_called_once()
            self.assertEqual(self.prompt(), {"query": "诛仙", "titles": ["另一部", "诛仙 第四季"]})

    def test_unsafe_lines_and_tail_stay_in_place_and_limit_is_applied_before_filtering(self):
        self.rows.insert(1, {"taskname": "https://pan.quark.cn/s/secret"})
        self.rows.extend([{"taskname": "作品 test-dummy-key"}] * 21)
        self.rows.append({"taskname": "never sent"})
        ranked, _ = self.rank()
        self.assertEqual(self.prompt()["titles"], ["诛仙 第三季", "诛仙 第四季"])
        self.assertEqual(len(ranked), len(self.rows))
        for i, original in enumerate(self.rows):
            self.assertIs(ranked[{0: 2, 2: 0}.get(i, i)], original)

    def test_invalid_indices_cannot_drop_duplicate_or_create_results(self):
        for invalid in ([True, 0], ["1", "0"], [1], [1, 1], [0, -1], [2, 1], [0, 1, 2],
                        [1.0, 0.0], None, [{"shareurl": "private"}, 1], "private"):
            self.post.return_value = reply(invalid)
            rows, message = self.rank()
            self.assertIs(rows, self.rows)
            self.assertIn("无效", message)
            self.assertNotIn("private", message)

    def test_incomplete_or_reasoning_only_replies_are_not_used_as_ranking(self):
        for reason, content, status in (
            ("length", "", "截断"), ("length", '{"order":[1,0]}', "截断"),
            ("stop", None, "未返回排序"), ("stop", " ", "未返回排序"),
        ):
            response = reply([])
            response._content = json.dumps({"choices": [{
                "finish_reason": reason, "message": {"content": content, "reasoning": "sensitive"}
            }]}).encode()
            self.post.return_value = response
            ranked, note = self.rank()
            self.assertIs(ranked, self.rows)
            self.assertIn(status, note)
            self.assertNotIn("sensitive", note)

    def test_single_fenced_json_is_validated_like_bare_json(self):
        for text, accepted in (
            ('```json\n{"order":[1,0]}\n```', True),
            ('```json\n{"order":[1,1]}\n```', False),
            ('text ```json\n{"order":[1,0]}\n```', False),
        ):
            response = reply([])
            response._content = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
            self.post.return_value = response
            ranked, note = self.rank()
            self.assertEqual(ranked, self.rows[::-1] if accepted else self.rows)
            self.assertEqual("已按标题" in note, accepted)

    def test_equal_titles_keep_local_publication_order(self):
        self.rows.append(dict(self.rows[1], channel="older"))
        self.post.return_value = reply([2, 1, 0])
        ranked, _ = self.rank()
        self.assertIs(ranked[0], self.rows[1])
        self.assertIs(ranked[1], self.rows[2])
        self.assertIs(ranked[2], self.rows[0])

    def test_rate_limit_has_bounded_cooldown_without_wait(self):
        response = reply([], 429)
        response.headers["Retry-After"] = "100000"
        self.post.side_effect = [response, reply([1, 0])]
        with patch.object(search_ai.time, "monotonic", return_value=1) as now:
            self.assertIn("限流", self.rank()[1])
            now.return_value = 599
            self.assertIn("限流", self.rank()[1])
            self.post.assert_called_once()
            now.return_value = 602
            self.assertEqual(self.rank()[0], self.rows[::-1])

    def test_fixed_failures_and_size_limit_do_not_expose_provider_response(self):
        oversized = reply([])
        oversized._content = b"private" * 10000
        malformed = reply([])
        malformed._content = b"not-json-private"
        for error in (oversized, malformed, requests.Timeout("private"), requests.ConnectionError("private"),
                      reply("private", 403), reply("private", 307), reply("private", 500)):
            self.post.side_effect = [error]
            rows, message = self.rank()
            self.assertIs(rows, self.rows)
            self.assertNotIn("private", message)
            self.assertNotIn("test-dummy-key", message)
            self.assertIn("原排序", message)

    def test_slow_body_and_concurrent_call_fall_back_without_retry(self):
        with patch.object(search_ai.time, "monotonic", side_effect=[100, 100, 111]):
            self.assertIn("超时", self.rank()[1])
        with search_ai._lock:
            self.assertIn("繁忙", self.rank()[1])
        self.post.assert_called_once()
