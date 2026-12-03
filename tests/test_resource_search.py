import unittest
import os
import threading
import time
from functools import partial
from unittest.mock import Mock, patch

import requests

from app.sdk.cloudsaver import CloudSaver
from app.sdk.common import SearchError, extract_share_urls, iso_to_cst, normalize_share_url
from app.sdk.pansou import PanSou
from resource_search import DEFAULT_PANSOU_SERVER, search_resources as aggregate_search_resources, search_web_resources

# Existing adapter cases isolate the index providers; web aggregation is tested below.
search_resources = partial(aggregate_search_resources, include_web=False)


URL = "https://pan.quark.cn/s/abc123"


def entry(url=URL, title="测试作品", date=""):
    return {"shareurl": url, "taskname": title, "datetime": date}


class SearchAdapterTests(unittest.TestCase):
    def setUp(self):
        wait = patch('app.sdk.pansou.time.sleep')
        self.wait = wait.start()
        self.addCleanup(wait.stop)

    def pansou(self, payload):
        client = PanSou("https://search.example/")
        client.session = Mock()
        client.session.post.return_value.json.return_value = payload
        return client

    def test_native_and_proxy_api_shapes(self):
        data = {"merged_by_type": {"quark": [{"url": URL, "note": "作品 简介：内容", "password": "aB12", "datetime": "2026-01-01T00:00:00Z"}]}}
        for payload in (data, {"code": 0, "data": data}):
            with self.subTest(payload=payload):
                client = self.pansou(payload)
                result = client.search("作品", True)
                self.assertEqual(result[0]["shareurl"], URL + "?pwd=aB12")
                self.assertEqual(result[0]["taskname"], "作品")
                self.assertEqual(result[0]["datetime"], "2026-01-01 08:00:00")
                call = client.session.post.call_args
                self.assertEqual(call.args[0], "https://search.example/api/search")
                self.assertIs(call.kwargs["json"]["refresh"], True)
                self.assertEqual(call.kwargs["timeout"], (5, 25))

    def test_empty_results_are_successful(self):
        for payload in ({"merged_by_type": {}}, {"total": 0}):
            client = self.pansou(payload)
            self.assertEqual(client.search("不存在"), [])
            self.assertEqual(client.session.post.call_count, 2)

    def test_cold_index_is_read_once_more_without_restarting_refresh(self):
        client = self.pansou({})
        client.session.post.return_value.json.side_effect = [
            {'total': 0}, {'merged_by_type': {'quark': [{'url': URL, 'note': '作品'}]}}]
        self.assertEqual(client.search('作品', refresh=True, plugins=['pansearch'])[0]['shareurl'], URL)
        self.wait.assert_called_once_with(12)
        calls = client.session.post.call_args_list
        self.assertEqual([call.kwargs['json']['refresh'] for call in calls], [True, False])
        self.assertTrue(all(call.kwargs['json']['plugins'] == ['pansearch'] for call in calls))
        self.assertEqual(calls[1].kwargs['timeout'], (3, 10))

    def test_index_monitor_skips_wait_and_errors_never_enter_empty_retry(self):
        client = self.pansou({'total': 0})
        self.assertEqual(client.search('作品', wait_for_index=False), [])
        client.session.post.assert_called_once()
        self.wait.assert_not_called()
        client.session.post.side_effect = requests.ReadTimeout()
        with self.assertRaises(SearchError):
            client.search('作品')
        self.wait.assert_not_called()

    def test_all_channels_and_raw_text_are_requested_and_parsed(self):
        payload = {"results": [{"title": "作品", "content": f"{URL} 提取码: ab12\nhttps://pan.quark.cn/s/def456 密码: cd34", "channel": "tg:anime"}]}
        client = self.pansou(payload)
        result = client.search("作品", channels=["anime"], plugins=["labi"])
        self.assertEqual([item["shareurl"] for item in result], [URL + "?pwd=ab12", "https://pan.quark.cn/s/def456?pwd=cd34"])
        self.assertEqual(result[0]["channel"], "tg:anime")
        params = client.session.post.call_args.kwargs["json"]
        self.assertEqual((params["src"], params["res"], params["plugins"]), ("plugin", "all", ["labi"]))
        self.assertNotIn("channels", params)

    def test_raw_links_keep_per_work_title(self):
        client = self.pansou({"results": [{"title": "本周作品合集", "links": [{"type": "quark", "url": URL, "password": "ab12", "work_title": "作品第二季"}]}]})
        result = client.search("作品")
        self.assertEqual(result[0]["taskname"], "作品第二季")
        self.assertEqual(result[0]["shareurl"], URL + "?pwd=ab12")

    def test_raw_telegram_noise_is_filtered_before_sniffing(self):
        client = self.pansou({"results": [{"title": "学生会也有洞！ 生徒会にも穴はある (2026)", "content": URL}, {"title": "家庭教育学习书籍", "content": "https://pan.quark.cn/s/wrong"}]})
        self.assertEqual([item["shareurl"] for item in client.search("学生会也有洞 (2026)")], [URL])

    def test_pansou_actual_title_overrides_merged_note_and_query_matches_in_body(self):
        payload = {"merged_by_type": {"quark": [{"url": URL, "note": "诛仙"}]},
                   "results": [{"title": "无上神帝", "note": "诛仙", "content": "相关推荐：诛仙", "url": URL}]}
        self.assertEqual([r["taskname"] for r in self.pansou(payload).search("诛仙")], ["无上神帝"])

    def test_structured_link_title_wins_over_duplicate_post_url(self):
        payload = {"results": [{"title": "诛仙", "url": URL,
                                "links": [{"type": "quark", "url": URL, "work_title": "无上神帝"}]}]}
        self.assertEqual(self.pansou(payload).search("诛仙")[0]["taskname"], "无上神帝")

    def test_password_from_another_link_is_not_assigned_to_structured_url(self):
        other = "https://pan.quark.cn/s/other"
        text = f"作品 {other} 提取码: ab12"
        pansou = self.pansou({"merged_by_type": {"quark": [{"url": URL, "note": text}]}})
        cloudsaver = CloudSaver("https://search.example")
        for results in (pansou.search("作品"), cloudsaver.clean_search_results([{"list": [{"title": "作品", "content": text, "cloudLinks": [{"cloudType": "quark", "link": URL}]}]}])):
            with self.subTest(results=results):
                self.assertEqual([item["shareurl"] for item in results], [URL, other + "?pwd=ab12"])

    def test_unscoped_password_is_not_assigned_to_multiple_structured_links(self):
        other = "https://pan.quark.cn/s/other"
        pansou = self.pansou({"results": [{"title": "作品", "content": "提取码: ab12", "links": [{"type": "quark", "url": URL}, {"type": "quark", "url": other}]}]})
        cloudsaver = CloudSaver("https://search.example")
        for results in (pansou.search("作品"), cloudsaver.clean_search_results([{"list": [{"content": "提取码: ab12", "cloudLinks": [{"cloudType": "quark", "link": URL}, {"cloudType": "quark", "link": other}]}]}])):
            self.assertEqual([item["shareurl"] for item in results], [URL, other])

    def test_text_sniffer_handles_html_emoji_and_separate_passwords(self):
        text = f'<a href="{URL}?pwd=ab12&amp;utm=x">作品</a>\nhttps://pan.quark.cn/s/def456📁 提取码: cd34\nhttps://evil.test/s/nope'
        self.assertEqual(extract_share_urls(text), [URL + "?pwd=ab12", "https://pan.quark.cn/s/def456?pwd=cd34"])
        self.assertEqual(extract_share_urls("https://pan.quark.cn.evil.test/s/abc123"), [])
        self.assertEqual(extract_share_urls(f"{URL}\nhttps://other.example/download 密码: ab12"), [URL])

    def test_failures_do_not_become_empty_results(self):
        for payload in ({"code": 401, "message": "登录失效"}, {"error": "未授权"}, {"hello": "world"}, [], {"merged_by_type": {"quark": {}}}):
            with self.subTest(payload=payload), self.assertRaises(SearchError):
                self.pansou(payload).search("作品")

    def test_network_timeout_is_explicit(self):
        client = self.pansou({})
        client.session.post.side_effect = requests.Timeout("secret URL")
        with self.assertRaisesRegex(SearchError, "Timeout") as error:
            client.search("作品")
        self.assertNotIn("secret", str(error.exception))

    def test_upstream_protocol_error_reads_only_prefix_and_hides_body(self):
        client = self.pansou({})
        response = client.session.post.return_value
        response.status_code = 400
        prefix = b"<title>400 The plain HTTP request was sent to HTTPS port</title> unsafe-secret"
        chunks = iter([prefix, b"unread-body"])
        response.iter_content.return_value = chunks
        with self.assertRaisesRegex(SearchError, "^搜索源上游协议错误$") as error:
            client.search("作品")
        self.assertNotIn("unsafe-secret", str(error.exception))
        self.assertEqual(next(chunks), b"unread-body")
        response.iter_content.assert_called_once_with(chunk_size=2048)
        response.json.assert_not_called()
        response.close.assert_called_once()
        client.session.post.assert_called_once()
        self.assertIs(client.session.post.call_args.kwargs["stream"], True)

    def test_other_http_errors_are_not_misclassified_or_retried(self):
        marker = b"The plain HTTP request was sent to HTTPS port"
        for status, chunks in ((400, [b"Bad request"]), (400, [b"x" * 2048, marker]),
                               (403, [marker]), (500, [marker])):
            with self.subTest(status=status, prefix=chunks[0][:20]):
                client = self.pansou({})
                response = client.session.post.return_value
                response.status_code = status
                response.iter_content.return_value = iter(chunks)
                response.raise_for_status.side_effect = requests.HTTPError(response=response)
                with self.assertRaisesRegex(SearchError, f"^HTTP {status}$"):
                    client.search("作品")
                response.close.assert_called_once()
                client.session.post.assert_called_once()
                if status != 400:
                    response.iter_content.assert_not_called()

    def test_bad_date_does_not_drop_valid_links(self):
        client = self.pansou({"merged_by_type": {"quark": [{"url": URL, "datetime": "unknown", "note": None}]}})
        self.assertEqual(client.search("作品")[0]["datetime"], "")
        self.assertEqual(iso_to_cst("2026-01-01T00:00:00"), "2026-01-01 08:00:00")

    def test_normalize_quark_link_and_password(self):
        self.assertEqual(normalize_share_url(f"链接：{URL} 提取码：bA12"), URL + "?pwd=bA12")
        self.assertEqual(normalize_share_url(URL + "?utm_source=x&amp;pwd=ab12", "zz99"), URL + "?pwd=ab12")
        self.assertEqual(normalize_share_url(URL, context="密码: 1234"), URL + "?pwd=1234")
        self.assertEqual(normalize_share_url(URL + "#/list/share/" + "a" * 32, "abcd"), URL + "?pwd=abcd#/list/share/" + "a" * 32)

    def test_reject_other_hosts_and_invalid_urls(self):
        for url in ("javascript:alert(1)", "https://pan.quark.cn.evil.test/s/abc", "https://evil.test/s/abc", "https://user@pan.quark.cn/s/abc", "https://pan.quark.cn/not-share", None):
            with self.subTest(url=url):
                self.assertEqual(normalize_share_url(url), "")

    def test_cloudsaver_refreshes_expired_login(self):
        client = CloudSaver("https://search.example/")
        client.search = Mock(side_effect=[{"success": False, "auth_error": True}, {"success": True, "data": []}])
        client.login = Mock(return_value={"success": True, "token": "new"})
        result = client.auto_login_search("作品")
        self.assertTrue(result["success"])
        self.assertEqual(result["new_token"], "new")
        self.assertEqual(client.search.call_count, 2)

    def test_cloudsaver_normalizes_password(self):
        data = [{"list": [{"title": "名称：作品", "content": "提取码：4321", "pubDate": "bad date", "cloudLinks": [{"cloudType": "quark", "link": URL}]}]}]
        result = CloudSaver("https://search.example").clean_search_results(data)
        self.assertEqual(result[0]["shareurl"], URL + "?pwd=4321")
        self.assertEqual(result[0]["taskname"], "作品")

    def test_cloudsaver_skips_null_channel_and_link_lists(self):
        data = [{"list": None}, {"list": [{"cloudLinks": None}]}]
        self.assertEqual(CloudSaver("https://search.example").clean_search_results(data), [])

    def test_cloudsaver_sniffs_text_without_structured_links(self):
        data = [{"list": [{"title": "作品", "content": f"{URL} 提取码: ab12\nhttps://pan.quark.cn/s/def456 提取码: cd34", "cloudLinks": None, "channelId": "anime"}]}]
        result = CloudSaver("https://search.example").clean_search_results(data)
        self.assertEqual([item["shareurl"] for item in result], [URL + "?pwd=ab12", "https://pan.quark.cn/s/def456?pwd=cd34"])
        self.assertEqual(result[0]["channel"], "anime")

    def test_malformed_optional_link_lists_do_not_discard_text(self):
        self.assertEqual(self.pansou({"results": [{"title": "作品", "content": URL, "links": 5}]}).search("作品")[0]["shareurl"], URL)
        self.assertEqual(CloudSaver("https://search.example").clean_search_results([{"list": [{"content": URL, "cloudLinks": 5}]}])[0]["shareurl"], URL)


class SharedSearchTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"PANSOU_FALLBACK_SERVERS": ""})
        env.start()
        self.addCleanup(env.stop)

    @patch("resource_search.PanSou")
    def test_default_source_works_without_configuration(self, pansou):
        pansou.return_value.search.return_value = [entry()]
        result = search_resources("作品", {})
        self.assertTrue(result["success"])
        self.assertEqual(result["data"][0]["shareurl"], URL)
        pansou.assert_called_once_with(DEFAULT_PANSOU_SERVER, token="")
        pansou.return_value.session.close.assert_called_once()

    @patch("resource_search.PanSou")
    def test_fallback_retains_primary_error_without_forwarding_token(self, pansou):
        pansou.return_value.search.side_effect = [SearchError("offline"), [entry()]]
        result = search_resources("作品", {"source": {"pansou": {"server": "https://primary.example", "token": "private", "fallback_servers": "https://backup.example"}}})
        self.assertTrue(result["success"])
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["errors"][0]["message"], "offline")
        self.assertEqual(pansou.call_args_list[1].kwargs["token"], "")

    @patch("resource_search.PanSou")
    def test_empty_primary_also_uses_configured_fallback(self, pansou):
        pansou.return_value.search.side_effect = [[], [entry()]]
        result = search_resources("作品", {"source": {"pansou": {"fallback_servers": ["https://backup.example"]}}})
        self.assertTrue(result["data"])

    @patch("resource_search.PanSou")
    def test_failed_fallback_is_skipped_for_aliases_but_retried_in_next_find(self, pansou):
        primary, backup = Mock(), Mock()
        primary.search.side_effect = [[], [entry()], []]
        backup.search.side_effect = [SearchError("网络请求失败 (ReadTimeout)"), []]
        pansou.side_effect = lambda server, **kwargs: primary if server == DEFAULT_PANSOU_SERVER else backup
        config = {"source": {"pansou": {"fallback_servers": ["https://backup.example"]}}}
        failed_sources = set()
        first = search_resources("作品", config, failed_sources=failed_sources)
        self.assertTrue(first["success"])
        self.assertEqual(first["data"], [])
        self.assertEqual(first["errors"], [{"source": "PanSou 聚合 1", "message": "网络请求失败 (ReadTimeout)"}])
        self.assertEqual(failed_sources, {("PanSou 聚合 1", "https://backup.example")})
        second = search_resources("另一个译名", config, failed_sources=failed_sources)
        self.assertEqual(second["data"][0]["shareurl"], URL)
        self.assertEqual(backup.search.call_count, 1)
        self.assertEqual([call.args[0] for call in primary.search.call_args_list], ["作品", "另一个译名"])
        search_resources("下次运行", config, failed_sources=set())
        self.assertEqual(backup.search.call_count, 2)

    @patch("resource_search.PanSou")
    def test_all_suppressed_sources_are_not_reported_as_disabled(self, pansou):
        pansou.return_value.search.side_effect = ValueError("invalid JSON")
        failed_sources = set()
        first = search_resources("作品", {}, failed_sources=failed_sources)
        second = search_resources("别名", {}, failed_sources=failed_sources)
        self.assertFalse(first["success"])
        self.assertIn("invalid JSON", first["message"])
        self.assertFalse(second["success"])
        self.assertIn("此前失败", second["message"])
        self.assertNotIn("没有启用", second["message"])
        pansou.return_value.search.assert_called_once()

    @patch("resource_search.PanSou")
    def test_default_calls_do_not_keep_failed_sources(self, pansou):
        pansou.return_value.search.side_effect = [SearchError("offline"), [entry()]]
        self.assertFalse(search_resources("作品", {})["success"])
        self.assertTrue(search_resources("作品", {})["success"])
        self.assertEqual(pansou.return_value.search.call_count, 2)

    @patch("resource_search.CloudSaver")
    @patch("resource_search.PanSou")
    def test_nonempty_sources_are_aggregated_and_merge_provenance(self, pansou, cloudsaver):
        clients = {url: Mock() for url in ("https://primary.example", "https://backup.example")}
        clients["https://primary.example"].search.return_value = [{**entry(), "channel": "tg:first"}]
        clients["https://backup.example"].search.return_value = [{**entry(URL + "?pwd=1234"), "channel": "plugin:labi"}, entry("https://pan.quark.cn/s/extra")]
        pansou.side_effect = lambda server, **kwargs: clients[server]
        cloudsaver.return_value.auto_login_search.return_value = {"success": True, "data": []}
        cloudsaver.return_value.clean_search_results.return_value = [entry("https://pan.quark.cn/s/cloudsaver")]
        result = search_resources("作品", {"source": {"pansou": {"server": "https://primary.example", "fallback_servers": ["https://backup.example"]}, "cloudsaver": {"server": "https://cloudsaver.example"}}})
        self.assertEqual(len(result["data"]), 3)
        merged = result["data"][0]
        self.assertEqual(merged["shareurl"], URL + "?pwd=1234")
        self.assertEqual(merged["channel"], "tg:first / plugin:labi")
        self.assertIn("PanSou 聚合 1", merged["source"])

    @patch("resource_search.PanSou")
    def test_environment_sources_are_deduplicated_bounded_and_disabled_together(self, pansou):
        pansou.return_value.search.return_value = []
        with patch.dict(os.environ, {"PANSOU_FALLBACK_SERVERS": DEFAULT_PANSOU_SERVER + "\nhttps://second.example\nhttps://third.example\nhttps://fourth.example"}):
            result = search_resources("作品", {})
            self.assertEqual(pansou.call_count, 3)
            self.assertIn("前三个", result["message"])
            pansou.reset_mock()
            search_resources("作品", {"source": {"pansou": {"enable": False}}})
            pansou.assert_not_called()

    @patch("resource_search.PanSou")
    def test_selection_is_validated_and_passed_to_every_server(self, pansou):
        pansou.return_value.search.return_value = []
        search_resources("作品", {"source": {"pansou": {"channels": "@anime, guoman\n@anime", "plugins": "labi zhizhen"}}})
        self.assertEqual(pansou.return_value.search.call_args.kwargs["channels"], ["anime", "guoman"])
        self.assertEqual(pansou.return_value.search.call_args.kwargs["plugins"], ["labi", "zhizhen"])
        pansou.reset_mock()
        result = search_resources("作品", {"source": {"pansou": {"plugins": "https://not-a-plugin.test"}}})
        self.assertFalse(result["success"])
        pansou.assert_not_called()

    @patch("resource_search.PanSou")
    def test_provider_queries_run_concurrently_with_at_most_two_workers(self, pansou):
        lock, gate = threading.Lock(), threading.Event()
        active, maximum = 0, 0
        def run(*args, **kwargs):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                if active == 2:
                    gate.set()
            self.assertTrue(gate.wait(2), "search sources were run serially")
            time.sleep(0.02)
            with lock:
                active -= 1
            return []
        pansou.return_value.search.side_effect = run
        search_resources("作品", {"source": {"pansou": {"fallback_servers": ["https://second.example", "https://third.example"]}}})
        self.assertEqual(maximum, 2)

    @patch("resource_search.PanSou")
    def test_all_failed_is_not_reported_as_zero_results(self, pansou):
        pansou.return_value.search.side_effect = SearchError("offline")
        result = search_resources("作品", {})
        self.assertFalse(result["success"])
        self.assertIn("offline", result["message"])

    @patch("resource_search.PanSou")
    def test_all_disabled_does_not_contact_public_source(self, pansou):
        result = search_resources("作品", {"source": {"pansou": {"enable": False}}})
        self.assertFalse(result["success"])
        pansou.assert_not_called()

    @patch("resource_search.PanSou")
    def test_dedup_prefers_password_even_if_older(self, pansou):
        pansou.return_value.search.return_value = [entry(date="2026-11-08"), entry(URL + "?pwd=1234", date="2026-11-01")]
        result = search_resources("作品", {})
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["shareurl"], URL + "?pwd=1234")

    @patch("resource_search.CloudSaver")
    @patch("resource_search.PanSou")
    def test_automatic_search_preserves_different_source_titles_and_only_shares_one_password_with_exact_folder(self, ps, cs):
        a, b = URL + "#/list/share/" + "a"*32, URL + "#/list/share/" + "b"*32
        ps.return_value.search.return_value = [entry(a, "无上神帝", "2026-12-03"), entry(b, "诛仙", "2026-12-02")]
        cs.return_value.auto_login_search.return_value = {"success": True, "data": []}
        cs.return_value.clean_search_results.return_value = [
            entry(a.replace("#", "?pwd=AB12#"), "诛仙 第四季", "2026-12-01")]
        config = {"source": {"cloudsaver": {"enable": True, "server": "https://cs.example", "token": "x"}}}
        rows = search_resources("诛仙", config, preserve_titles=True)["data"]
        self.assertEqual([(r["taskname"], r["shareurl"]) for r in rows],
                         [("无上神帝", a.replace("#", "?pwd=AB12#")), ("诛仙", b), ("诛仙 第四季", a.replace("#", "?pwd=AB12#"))])
        self.assertEqual(rows[0]["datetime"], "2026-12-03")
        self.assertEqual(len(search_resources("诛仙", config)["data"]), 2)

    @patch("resource_search.PanSou")
    def test_invalid_input_and_server_are_rejected(self, pansou):
        self.assertFalse(search_resources("a" * 201, {})["success"])
        self.assertTrue(search_resources(" ", {})["success"])
        result = search_resources("作品", {"source": {"pansou": {"server": "file:///secret"}}})
        self.assertFalse(result["success"])
        pansou.assert_not_called()


class WebAggregationTests(unittest.TestCase):
    @patch("resource_search.search_web_resources")
    @patch("resource_search.PanSou")
    def test_mixed_telegram_and_index_timestamps_are_sorted_without_type_error(self, pansou, web):
        pansou.return_value.search.return_value = [entry()]
        web.return_value = {"success": True, "errors": [], "data": [
            {**entry("https://pan.quark.cn/s/tgnew1234567"), "datetime": 1795305600},
            {**entry("https://pan.quark.cn/s/tgunknown123"), "datetime": 0},
        ]}
        result = aggregate_search_resources("作品", {})
        self.assertTrue(result["success"])
        self.assertEqual(result["data"][0]["shareurl"], "https://pan.quark.cn/s/tgnew1234567")
        self.assertEqual(result["data"][-1]["datetime"], 0)

    @patch("resource_search.report_progress")
    @patch("resource_search.PanSou")
    def test_source_progress_contains_label_and_query_without_credentials(self, pansou, progress):
        pansou.return_value.search.return_value = [entry()]
        config = {"source": {"pansou": {"server": "https://private.example", "token": "private-token"}}}
        result = aggregate_search_resources("作品", config, include_web=False)
        self.assertTrue(result["success"])
        progress.assert_called_once_with("search", source="PanSou", query="作品")
        self.assertNotIn("private", str(progress.call_args_list))

    @patch("resource_search.WebSearch")
    def test_failed_engines_are_shared_only_when_requested(self, web):
        failed_engines = {"Google"}
        web.return_value.search.return_value = [entry()]
        web.return_value.errors = []
        self.assertTrue(search_web_resources(" 作品 ", {}, failed_engines=failed_engines)["success"])
        web.return_value.search.assert_called_once_with("作品", refresh=False, channel_config={}, include_engines=True, failed_engines=failed_engines)
        self.assertIs(web.return_value.search.call_args.kwargs["failed_engines"], failed_engines)
        web.return_value.search.reset_mock()
        search_web_resources("作品", {})
        web.return_value.search.assert_called_once_with("作品", refresh=False, channel_config={}, include_engines=True)

    @patch("resource_search.WebSearch")
    def test_web_search_defaults_on_and_preserves_partial_engine_failure(self, web):
        web.return_value.search.return_value = [{**entry(), "source": "DuckDuckGo", "page_url": "https://public.example/post"}]
        web.return_value.errors = ["Bing: 连接超时"]
        result = aggregate_search_resources("作品", {"source": {"pansou": {"enable": False}}})
        self.assertTrue(result["success"])
        self.assertEqual(result["data"][0]["source"], "DuckDuckGo")
        self.assertEqual(result["data"][0]["page_url"], "https://public.example/post")
        self.assertIn("Bing", result["message"])
        web.return_value.session.close.assert_called_once()

    @patch("resource_search.WebSearch")
    def test_disabled_web_and_channels_never_contact_public_sources(self, web):
        result = search_web_resources("作品", {"source": {"websearch": {"enable": False}, "channelsearch": {"enable": False}}})
        self.assertEqual(result["data"], [])
        web.assert_not_called()

    @patch("resource_search.WebSearch")
    def test_channel_source_can_run_with_general_web_engines_disabled(self, web):
        web.return_value.search.return_value = [entry()]
        web.return_value.errors = []
        channels = {"telegram_channels": ["Anime_Test"], "qq_channels": []}
        result = search_web_resources("作品", {"source": {"websearch": {"enable": False}, "channelsearch": channels}})
        self.assertTrue(result["data"])
        web.return_value.search.assert_called_once_with("作品", refresh=False, channel_config=channels, include_engines=False)

    @patch("resource_search.WebSearch")
    def test_channel_diagnostics_preserve_source_without_secret_details(self, web):
        web.return_value.search.return_value = []
        web.return_value.errors = ["Telegram @Anime_Test: 网页 HTTP 429 token=SECRET", "腾讯频道 pd26778899: 频道页面要求人工验证或浏览器验证"]
        result = search_web_resources("作品", {})
        self.assertEqual(result["errors"], [{"source": "频道索引 Telegram @Anime_Test", "message": "HTTP 429"},
                                            {"source": "频道索引 腾讯频道 pd26778899", "message": "需要人工验证"}])
        self.assertNotIn("SECRET", str(result))

    @patch("resource_search.WebSearch")
    def test_web_failure_remains_a_source_error(self, web):
        web.return_value.search.side_effect = SearchError("搜索引擎要求验证码")
        result = search_web_resources("作品", {})
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["message"], "需要人工验证")
        web.return_value.session.close.assert_called_once()

    @patch("resource_search.WebSearch")
    def test_all_engine_failures_remain_separate_in_web_and_aggregate_results(self, web):
        web.return_value.errors = ["DuckDuckGo: 网页域名解析失败", "Bing: 网页请求失败 (ProxyError)",
                                  "Google: 要求人工验证", "Sogou: 搜狗要求人工验证", "Meijusou: 网页请求失败 (ReadTimeout)"]
        web.return_value.search.side_effect = SearchError("；".join(web.return_value.errors))
        expected = [{"source": "网页搜索 DuckDuckGo", "message": "DNS 域名解析失败"},
                    {"source": "网页搜索 Bing", "message": "代理连接失败"},
                    {"source": "网页搜索 Google", "message": "需要人工验证"},
                    {"source": "网页搜索 Sogou", "message": "需要人工验证"},
                    {"source": "网页搜索 Meijusou", "message": "请求超时"}]
        result = search_web_resources("作品", {})
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"], expected)
        result = aggregate_search_resources("作品", {"source": {"pansou": {"enable": False}}})
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"], expected)

    @patch("resource_search.WebSearch")
    def test_landing_page_diagnostics_keep_engine_without_exposing_error_secrets(self, web):
        web.return_value.search.return_value = []
        web.return_value.errors = ["Bing 落地页: 网页地址解析到了非公网 IP，已拒绝访问",
                                   "DuckDuckGo: InternalError https://user:password@example.com/?token=SECRET",
                                   "Google 落地页: 网页 HTTP 403 token=SECRET",
                                   "https://secret.example?password=SECRET: unexpected"]
        result = search_web_resources("作品", {})
        self.assertEqual(result["errors"], [
            {"source": "网页搜索 Bing 落地页", "message": "地址解析为非公网 IP，已拒绝访问"},
            {"source": "网页搜索 DuckDuckGo", "message": "查询失败"},
            {"source": "网页搜索 Google 落地页", "message": "HTTP 403"},
            {"source": "网页搜索", "message": "查询失败"},
        ])
        self.assertNotIn("SECRET", str(result))
        self.assertNotIn("password", str(result))

    @patch("resource_search.WebSearch")
    def test_web_diagnostic_categories_are_specific_safe_and_stable(self, web):
        cases = [
            ("网页域名解析失败", "DNS 域名解析失败"),
            ("网页请求失败 (InvalidProxyURL)", "代理配置无效"),
            ("网页请求失败 (SSLError): certificate verify failed", "TLS 或证书连接失败"),
            ("TLS 证书验证失败", "TLS 或证书连接失败"),
            ("DuckDuckGo 要求人工验证", "需要人工验证"),
            ("网页请求失败 (ReadTimeoutError)", "请求超时"),
            ("网页搜索已达到本次时间预算", "达到本次查询时间预算"),
            ("Bing 未返回 RSS，可能需要验证或服务不可用", "响应格式异常"),
            ("网页 HTTP 403", "HTTP 403"),
            ("网页超过 1 MiB 读取上限", "网页超过读取限制"),
            ("仅允许无账号的公网 HTTP(S) 网页地址", "网页地址不符合访问规则"),
        ]
        web.return_value.search.return_value = []
        for message, expected in cases:
            with self.subTest(message=message):
                web.return_value.errors = ["Bing: " + message]
                result = search_web_resources("作品", {})
                self.assertEqual(result["errors"], [{"source": "网页搜索 Bing", "message": expected}])
                web.return_value.errors = ["Bing: " + expected]
                self.assertEqual(search_web_resources("作品", {})["errors"][0]["message"], expected)

    @patch("resource_search.WebSearch")
    @patch("resource_search.PanSou")
    def test_web_and_index_duplicates_keep_both_sources_and_password(self, pansou, web):
        pansou.return_value.search.return_value = [entry()]
        web.return_value.search.return_value = [{**entry(URL + "?pwd=1234"), "source": "DuckDuckGo"}]
        web.return_value.errors = []
        result = aggregate_search_resources("作品", {})
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["shareurl"], URL + "?pwd=1234")
        self.assertIn("PanSou", result["data"][0]["source"])
        self.assertIn("DuckDuckGo", result["data"][0]["source"])


if __name__ == "__main__":
    unittest.main()
