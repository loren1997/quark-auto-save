import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import quark_auto_save as qas
import resource_search as search
from scripts import setup_cloudsaver

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
with contextlib.redirect_stdout(io.StringIO()):
    import run as web


class SearchUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auth = self.root / "login.json"
        self.secret = "private-cloudsaver-password"
        self.auth.write_text(json.dumps({"username": "managed", "password": self.secret}))
        self.enterContext(patch.object(search, "CLOUDSAVER_LOGIN", self.auth))
        self.config = {"source": {"cloudsaver": {"enable": True}, "pansou": {"enable": False},
                                  "channelsearch": {"enable": False}, "websearch": {"enable": False}}}
        self.enterContext(patch.dict(os.environ, {"QAS_OPENROUTER_API_KEY": ""}))
        self.info = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_internal_credentials_stay_internal_and_search_runs(self):
        with patch("resource_search.CloudSaver") as client:
            client.return_value.auto_login_search.return_value = {"success": True, "data": []}
            client.return_value.clean_search_results.return_value = [
                {"shareurl": "https://pan.quark.cn/s/abc123", "channel": "ch", "taskname": "作品"}]
            res = search.search_resources("作品", self.config, include_web=False)
            self.assertTrue(res["success"])
            self.assertEqual(res["data"][0]["source"], "CloudSaver")
            client.assert_called_once_with("http://cloudsaver:8008")
            client.return_value.set_auth.assert_called_once_with("managed", self.secret, "")
            self.assertFalse(client.return_value.session.trust_env)
            self.assertNotIn(self.secret, str(self.config) + str(res) + self.info.getvalue())
            client.reset_mock()
            self.config["source"]["cloudsaver"]["enable"] = False
            search.search_resources("作品", self.config, include_web=False)
            client.assert_not_called()
        for key in ["server", "username", "password", "token"]:
            self.assertIsNone(search.managed_cloudsaver({key: "custom"}))
        self.auth.write_text("invalid json")
        self.assertIsNone(search.managed_cloudsaver({}))

    def test_handled_archive_progress_in_merged_results(self):
        self.config["source"].update(telegram_web={"enable": True}, cloudsaver={"enable": False})
        info = {"channel_checked": 26, "channel_total": 27, "channel_failed": 1,
                "channel_pages": 2, "direct_dialogs": 15}
        with patch("app.sdk.telegram_web.TelegramWeb") as tg:
            tg.return_value.search.return_value = {"success": True, "results": [], "progress": info,
                                                    "data": {"archived_count": 28}}
            result = search.search_resources("作品", self.config)
        self.assertEqual(result["archive_coverage"], info)
        self.assertIn("26/27", self.info.getvalue())

    def test_cross_source_priority_and_ai_cannot_replace_validation(self):
        task = {"taskname": "诛仙(2022)", "replace": "{TASKNAME}.S04E{E}.{EXT}"}
        candidates = [dict(taskname="诛仙 第4季", shareurl=f"https://pan.quark.cn/s/abcdef{i:03}",
                           source_type="telegram_web") for i in range(50)]
        cs = dict(taskname="【国漫】诛仙 第四季 (2026)4K 更新19集", source="CloudSaver",
                  shareurl="https://pan.quark.cn/s/fedcba123")
        other = dict(taskname="无上神帝 (2020)", source="CloudSaver", content="诛仙",
                     shareurl="https://pan.quark.cn/s/efdcba123")
        with patch("app.sdk.search_ai.rerank", side_effect=lambda q, rows, c, season: (rows, "")) as ai:
            out = qas._order_search_candidates(task, [other, *candidates, cs, cs], [], self.config)
        self.assertEqual(out[:2], [candidates[0], cs])
        self.assertEqual(out.count(cs), 1)
        self.assertNotIn(other, ai.call_args.args[1])
        self.assertEqual(ai.call_args.kwargs["season"], 4)
        self.assertFalse(qas.resource_description_matches(task, other, []))

    def test_expired_bulk_cannot_hide_second_cloudsaver_candidate(self):
        task = {"taskname": "灵境行者 (2026)", "replace": "{TASKNAME}.S01E{E}.{EXT}"}
        many = [dict(taskname="灵境行者", source_type="telegram_web",
                     shareurl=f"https://pan.quark.cn/s/abc{i:09}") for i in range(50)]
        cloud = [dict(taskname="灵境行者", source="CloudSaver",
                      shareurl=f"https://pan.quark.cn/s/def{i:09}") for i in range(2)]
        ordered = qas._order_search_candidates(task, many + cloud, [], self.config)
        self.assertEqual(ordered[:4], [many[0], cloud[0], many[1], cloud[1]])
        self.assertEqual([x for x in ordered if x not in cloud], many)

    def test_ai_settings_are_write_only_and_survive_an_unrelated_save(self):
        path = self.root / "config.json"
        self.config.update(webui={"username": "fixture", "password": "fixture"}, tasklist=[])
        qas.Config.write_json(str(path), self.config)
        self.enterContext(patch.object(web, "CONFIG_PATH", str(path)))
        self.enterContext(patch.object(web, "is_login", return_value=True))
        self.enterContext(patch.object(web, "get_login_token", return_value="test"))
        self.enterContext(patch.object(web, "reload_tasks", return_value=True))
        client = web.app.test_client()
        secret = "sk-or-unique-test-secret"
        def save(**fields):
            return client.post("/update", json={"source": {"search_ai": fields}})
        self.assertEqual(save(enable=True).status_code, 400)
        self.assertEqual(save(enable=True, api_key=secret).status_code, 200)
        result = client.get("/data")
        self.assertNotIn(secret, result.text)
        self.assertNotIn(self.secret, result.text)
        self.assertTrue(result.json["search_features"]["ai_key"])
        self.assertTrue(result.json["search_features"]["cloudsaver"])
        self.assertEqual(save(enable=True, api_key="").status_code, 200)
        self.assertEqual(qas.Config.read_json(str(path))["source"]["search_ai"]["api_key"], secret)
        self.assertEqual(save(enable=False, clear_key=True).status_code, 200)
        self.assertFalse(client.get("/data").json["search_features"]["ai_key"])

    def test_sidecar_is_private_and_does_not_replace_download_mount(self):
        self.root.chmod(0o700)
        cfg = {"services": {setup_cloudsaver.SERVICE: {}}}
        self.enterContext(contextlib.chdir(self.root))
        (self.root / "config").mkdir()
        (self.root / "config/quark_config.json").write_text(json.dumps(self.config))
        target = {"volumes": ["video:/downloads"]}
        overlay = {"services": {setup_cloudsaver.SERVICE: target}}
        with patch("scripts.setup_cloudsaver.subprocess.check_output", return_value="app"), \
                patch("scripts.setup_cloudsaver.subprocess.run") as run:
            run.return_value.stdout = ""
            setup_cloudsaver.prepare_cloudsaver(["compose"], cfg, overlay)
            calls = run.call_args_list
            self.assertNotIn("ports", json.loads(calls[0].kwargs["input"])["services"]["cloudsaver"])
            login, initialized, channels = json.loads(calls[-1].kwargs["input"])
            self.assertFalse(initialized)
            self.assertNotIn(login["password"], str(calls[-1].args))
            self.assertEqual(len(channels), 7)
        self.assertEqual(target["volumes"][0], "video:/downloads")
        self.assertEqual(target["volumes"][1]["target"], str(Path("/run/secrets/qas-cloudsaver.json").as_posix()))
        self.assertTrue(target["volumes"][1]["read_only"])
        self.assertNotIn(login["password"], str(overlay))
