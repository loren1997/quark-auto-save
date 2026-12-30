import json
import unittest
from unittest.mock import patch

import requests

from app.sdk.cloudsaver import CloudSaver


SHARE = "https://pan.quark.cn/s/abc123"


def reply(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    response._content_consumed = True
    return response


class CloudSaverClientTests(unittest.TestCase):
    def setUp(self):
        self.client = CloudSaver("http://cloudsaver:8008/api/search/")
        self.addCleanup(self.client.session.close)
        self.send = self.enterContext(patch.object(self.client.session, "send"))
        self.send.return_value = None

    def test_password_only_configuration_authenticates_before_first_search(self):
        self.client.set_auth("user", "private")
        self.send.side_effect = [
            reply({"success": True, "data": {"token": "new"}}),
            reply({"success": True, "data": [{"list": []}]}),
            reply({"success": True, "data": []}),
        ]
        result = self.client.auto_login_search("诛仙", "234")
        self.assertEqual(result["data"], [{"list": []}])
        self.assertTrue(self.client.auto_login_search("作品")["success"])
        auth, first, second = self.send.call_args_list
        self.assertEqual(auth.args[0].url, "http://cloudsaver:8008/api/user/login")
        self.assertEqual(json.loads(auth.args[0].body), {"username": "user", "password": "private"})
        self.assertNotIn("Authorization", auth.args[0].headers)
        self.assertIn("/api/search?keyword=%E8%AF%9B%E4%BB%99&lastMessageId=234", first.args[0].url)
        for request in (first, second):
            self.assertEqual(request.args[0].headers["Authorization"], "Bearer new")
        for request in self.send.call_args_list:
            self.assertFalse(request.kwargs["allow_redirects"])
            self.assertTrue(request.kwargs["stream"])
            self.assertTrue(request.kwargs["timeout"])

    def test_expired_auth_refreshes_once_even_for_invalid_json_on_http_401(self):
        for body, status in ((b"invalid", 401), ({"message": "无效的 token"}, 200)):
            self.client.set_auth("user", "private", "old")
            self.send.reset_mock()
            self.send.side_effect = [
                reply(body, status),
                reply({"success": True, "data": {"token": "new"}}),
                reply({}, 401),
            ]
            result = self.client.auto_login_search("作品")
            self.assertTrue(result["auth_error"])
            self.assertNotIn("new_token", result)
            self.assertEqual(self.send.call_count, 3)
            self.assertNotIn("Authorization", self.send.call_args_list[1].args[0].headers)

    def test_token_only_and_uncredentialed_search_remain_supported(self):
        self.client.set_auth("", "", "token")
        self.send.side_effect = [reply({}, 401), reply({"success": True, "data": []})]
        self.assertTrue(self.client.auto_login_search("作品")["auth_error"])
        self.client.set_auth("", "")
        self.assertTrue(self.client.auto_login_search("作品")["success"])
        self.assertNotIn("Authorization", self.send.call_args.args[0].headers)
        self.assertEqual(self.send.call_count, 2)

    def test_malformed_login_redirects_and_server_messages_never_leak_credentials(self):
        self.client.set_auth("user", "private")
        for response in (
            reply({"success": False, "message": "private"}),
            reply({"success": True, "data": {"token": "invalid\r\nprivate"}}),
            reply(b"<html>private</html>"),
            reply({"success": True, "data": {"token": "private"}}, 307),
            reply(b"a" * (256 * 1024 + 1)),
            requests.Timeout("private"),
        ):
            with self.subTest(response=response):
                self.send.reset_mock()
                self.send.side_effect = [response]
                result = self.client.auto_login_search("作品")
                self.assertFalse(result["success"])
                self.assertNotIn("private", str(result))
                self.assertEqual(self.send.call_count, 1)

    def test_malformed_search_response_is_not_an_empty_success(self):
        for response in (reply({"success": True, "data": {}}), reply(b"invalid"), reply(b"[]" * 4300000)):
            self.send.side_effect = [response]
            self.assertFalse(self.client.search("作品")["success"])


class CloudSaverPostTests(unittest.TestCase):
    def setUp(self):
        self.client = CloudSaver("http://cloudsaver:8008")
        self.addCleanup(self.client.session.close)

    def test_v025_string_arrays_can_mix_drive_types_without_text_urls(self):
        result, = self.client.clean_search_results([{
            "id": "public", "list": [{
                "title": '名称：<b>诛<mark class="highlight">仙</mark></b> 第4季',
                "cloudType": "baidu",
                "cloudLinks": ["https://pan.baidu.com/s/abc123", SHARE],
                "content": "提取码: 1234",
                "pubDate": "2026-03-01T22:30:59Z",
            }],
        }])
        self.assertEqual(result["shareurl"], SHARE)
        self.assertEqual(result["taskname"], "诛仙 第4季")
        self.assertEqual(result["datetime"], "2026-03-02 06:30:59")
        self.assertEqual(result["channel"], "public")

    def test_structured_and_text_passwords_apply_only_to_their_folder(self):
        left, right = (SHARE + "#/list/share/" + letter * 32 for letter in "ab")
        rows = self.client.clean_search_results([{"channelInfo": {"id": "books"}, "list": [{
            "title": "合集",
            "content": f"无上神帝 {left}<br/>诛仙 {right} 提取码: c123",
            "cloudLinks": [{"cloudType": "quark", "link": left, "password": "a456"}, right],
        }]}])
        self.assertEqual([row["taskname"] for row in rows], ["无上神帝", "诛仙"])
        self.assertEqual([row["shareurl"] for row in rows],
                         [left.replace("#", "?pwd=a456#"), right.replace("#", "?pwd=c123#")])
        self.assertTrue(all(row["channel"] == "books" for row in rows))

    def test_duplicate_urls_keep_headings_and_newest_date_across_channels(self):
        def post(title, date):
            return {"title": title, "pubDate": date, "cloudLinks": [SHARE]}
        result = self.client.clean_search_results([
            {"id": "a", "list": [post("无上神帝", "bad date")]},
            {"id": "b", "list": [post("诛仙", 1704067200), post("诛仙", "1704153600000")]},
        ])
        self.assertEqual([(r["taskname"], r["datetime"], r["channel"]) for r in result],
                         [("诛仙", "2024-01-02 08:00:00", "b"), ("无上神帝", "", "a")])

    def test_malformed_channel_and_other_drive_passwords_do_not_break_results(self):
        rows = self.client.clean_search_results([None, {}, {"list": [False, {}, {
            "title": None, "tags": 2, "content": "https://pan.baidu.com/s/abc 提取码: zzzz",
            "cloudLinks": [SHARE], "pubDate": "9999-12-31T23:59:59Z",
        }]}])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["shareurl"], SHARE)
        self.assertEqual(rows[0]["datetime"], "")
        self.assertEqual(rows[0]["tags"], [])
