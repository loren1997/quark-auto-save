"""Optional browser smoke test: python tests/ui_smoke.py (requires Playwright)."""
import json
import re
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from flask import jsonify, request
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT))
import run as web


def main():
    output = ROOT / "test-results"
    output.mkdir(exist_ok=True)
    errors, runs, link_checks = [], [], []
    item = {"id": "bangumi:123", "title": "测试动漫", "search_title": "测试动漫",
            "year": "2026", "source": "Bangumi", "source_url": "https://bgm.tv/subject/123",
            "poster": "", "heat": 100, "heat_label": "Bangumi 在看人数", "schedule_note": "周播表"}
    donghua = dict(item, id="bilibili:123", title="国漫周更测试", search_title="国漫周更测试",
                   source="Bilibili", heat_label="Bilibili 追番人数")
    tv_animation = dict(item, id="tvmaze:77:s2", title="国漫第二季", search_title="国漫第二季", source="TVmaze")
    drama = dict(item, id="tvmaze:88:s1", title="电视剧测试", search_title="电视剧测试", source="TVmaze")
    failed_item = dict(item, id="bangumi:456", title="失败番剧", search_title="失败番剧")
    calendar = {"week_start": "2026-11-02", "week_end": "2026-11-08", "cached": True,
                "warnings": [], "notes": ["测试周播表"], "days": [
                    {"weekday": day, "label": f"星期{day}", "date": f"2026-11-{day + 1:02}",
                      "donghua": [donghua, tv_animation] if day == 1 else [tv_animation] if day == 4 else [],
                      "anime": [item, tv_animation] if day == 1 else [failed_item] if day == 3 else [],
                      "tv": [drama] if day == 1 else []} for day in range(1, 8)]}
    calendar_state = {"refreshing": True, "stale": True, "note": "首个快照中的缓存排期"}
    calendar_requests = []

    def calendar_snapshot(**kwargs):
        if kwargs.get("background"):
            calendar_requests.append(dict(kwargs))
        snapshot = json.loads(json.dumps(calendar))
        snapshot.update(refreshing=calendar_state["refreshing"], stale=calendar_state["stale"],
                        warnings=["TVmaze 暂不可用，已保留本周缓存"])
        snapshot["days"][0]["donghua"][0]["schedule_note"] = calendar_state["note"]
        return snapshot

    web.get_calendar = calendar_snapshot
    web.get_search_aliases = lambda entry: []
    web.managed_cloudsaver = lambda settings: None
    web.search_resources = lambda *args, **kwargs: {
        "success": False, "data": [], "message": "PanSou: 搜索源暂时不可用", "errors": []}
    web.Quark.find_valid_resource = lambda self, task, config: (
        {"success": False, "code": "no_match", "error": "未找到可验证的视频资源",
         "queries": ["失败番剧", "Test Anime"], "source_errors": [{"source": "网页搜索", "message": "请求超时"}]}
        if "失败番剧" in task["taskname"] else
        {"success": True, "candidate": {"shareurl": "https://pan.quark.cn/s/abc123", "stoken": "NEVER_SAVE"}})

    def verify_link(self, task, shareurl):
        link_checks.append((task["taskname"], shareurl))
        return {"success": True, "candidate": {"shareurl": shareurl, "stoken": "NEVER_SAVE"}}

    web.Quark.verify_resource_link = verify_link
    web.reload_tasks = lambda: True
    web.task_plugins_config_default = {"aria2": {"auto_download": False, "download_subdir": False}}

    records = []
    hold_list = threading.Event()
    list_started = threading.Event()
    release_list = threading.Event()
    hold_detail = threading.Event()
    detail_started = threading.Event()
    release_detail = threading.Event()
    extra_lines = []
    recovery_lines = []
    download_results = []

    def fake_runs():
        if request.method == "GET":
            snapshot = json.loads(json.dumps(records))
            if hold_list.is_set():
                hold_list.clear()
                list_started.set()
                assert release_list.wait(10), "test did not release the delayed list response"
            return jsonify(success=True, data=snapshot)
        payload = request.get_json()
        runs.append(payload)
        record = dict(id=f"{len(runs):032x}", status="running", trigger="discovery" if "discovery_id" in payload else "manual",
                      task="测试动漫" if payload.get("discovery_id") == item["id"] else "失败番剧" if "discovery_id" in payload else "测试动漫",
                      stage="search", source="站内搜索 Meijusou", query="测试动漫 第2集",
                      created_at="2026-11-10T01:00:00+08:00", started_at="2026-11-10T01:00:00+08:00",
                      finished_at=None, error="", exit_code=None, discovery_id=payload.get("discovery_id", ""))
        if payload.get("source_mode") == "original":
            record["trigger"] = "manual_original"
        if payload.get("tasklist"):
            name = payload["tasklist"][0]["taskname"]
            index = next(i for i, task in enumerate(web.config_data["tasklist"]) if task["taskname"] == name)
            record.update(task=name, task_name=name, task_index=index)
        if ("discovery_id" in payload or payload.get("tasklist")) and any(row["status"] == "running" for row in records):
            record.update(status="queued", started_at=None)
        records.insert(0, record)
        return jsonify(success=True, data=record), 202

    def fake_detail(run_id):
        record = next(record for record in records if record["id"] == run_id)
        lines = ["正在查询站内来源", "正在验证候选分享中的第 2 集"]
        if record["status"] in {"failed", "waiting"}:
            lines.append("网页搜索：请求超时；未找到可验证的视频资源，订阅未创建")
        elif record["status"] == "succeeded":
            lines.append("测试转存完成，Aria2 已接收下载任务")
            lines.extend(extra_lines)
        if record["trigger"] == "https_recovery":
            lines = list(recovery_lines)
        after = int(request.args.get("after", "0"))
        if hold_detail.is_set():
            hold_detail.clear()
            detail_started.set()
            assert release_detail.wait(10), "test did not release delayed log response"
        return jsonify(success=True, data=dict(record, cursor=len(lines), first_cursor=1, truncated=False,
                       download_results=list(download_results) if record["trigger"] == "discovery" else [],
                       logs=[dict(cursor=i+1, text=line) for i, line in enumerate(lines) if i+1 > after]))

    def finish_run():
        record, payload = records[0], runs[-1]
        if payload.get("discovery_id"):
            with web.app.app_context():
                response = web.subscribe_discovery_payload({"id": payload["discovery_id"]})
                data = (response[0] if isinstance(response, tuple) else response).get_json()
            record.update(status="succeeded" if data["success"] else "waiting" if data.get("pending") else "failed", error=data.get("message", "") if not data["success"] else "")
        else:
            record["status"] = "succeeded"
        record.update(finished_at="2026-11-10T01:01:00+08:00", exit_code=0 if record["status"] == "succeeded" else 1)

    web.app.view_functions["runs"] = fake_runs
    web.app.view_functions["run_detail"] = fake_detail
    with tempfile.TemporaryDirectory() as folder, \
            patch.dict("os.environ", {"QAS_OPENROUTER_API_KEY": ""}), \
            patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected backend network")):
        web.CONFIG_PATH = str(Path(folder) / "config.json")
        config = dict(webui={"username": "test", "password": "test-password"},
                      cookie=["TEST_COOKIE"], crontab="0 8 * * *", magic_regex={}, push_config={},
                      discovery={"savepath": "/cartoon", "auto_download": False},
                      plugins={"aria2": {"host_port": "", "secret": "", "dir": ""}})
        config["tasklist"] = [{"taskname": "已有任务", "shareurl": "", "savepath": "/测试",
                               "pattern": "", "replace": "", "runweek": list(range(1, 8))}]
        web.Config.write_json(web.CONFIG_PATH, config)
        web.config_data = config
        server = make_server("127.0.0.1", 0, web.app, threaded=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1440, "height": 1000}, service_workers="block")
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("console", lambda message: print("Browser console:", message.text)
                        if message.type == "error" and "Vue warn" in message.text else None)
                # Let loopback requests reach the worker while the test waits on its threading events.
                base = f"http://127.0.0.1:{server.server_port}/"
                page.route(re.compile(f"^(?!{re.escape(base)})"), lambda route: route.abort())
                page.route("https://api.github.com/**", lambda route: route.fulfill(json=[{"name": "dev"}]))
                page.route("**/api/telegram/web/status", lambda route: route.fulfill(
                    json={"success": True, "data": {"authorized": False}}))
                page.goto(base)
                page.locator('input[name="username"]').fill("test")
                page.locator('input[name="password"]').fill("test-password")
                page.locator('button[type="submit"]').click()
                with page.expect_response(lambda response: urlsplit(response.url).path == "/api/discovery") as initial_calendar:
                    page.get_by_role("link", name="热门追更").click()
                first_snapshot = initial_calendar.value.json()["data"]
                assert first_snapshot["refreshing"] and first_snapshot["stale"]
                assert first_snapshot["days"][0]["donghua"]
                page.get_by_role("button", name="周一", exact=True).click()
                types = page.get_by_role("group", name="资源类型").get_by_role("button")
                assert types.all_text_contents() == ["动漫", "电视剧"]
                assert types.first.get_attribute("aria-pressed") == "true"
                cards = page.locator("article:visible")
                empty_day = page.locator("p:visible").filter(has_text="当天暂无已收录的更新")
                page.get_by_role("heading", name="1. 国漫周更测试").wait_for()
                assert set(cards.locator("h4").all_text_contents()) == {
                    "1. 国漫周更测试", "1. 测试动漫", "1. 国漫第二季"}
                page.get_by_text("首个快照中的缓存排期", exact=True).wait_for()
                assert page.get_by_role("button", name="更新中…", exact=True).is_disabled()
                assert calendar_requests[0] == {"background": True, "refresh": False}
                page.screenshot(path=str(output / "v311-calendar-first-snapshot.png"), full_page=True)

                # The existing two-second timer replaces stale card data in place.
                calendar_state.update(refreshing=False, stale=False, note="排期已自动更新")
                page.get_by_text("排期已自动更新", exact=True).wait_for(timeout=7000)
                assert len(calendar_requests) >= 2
                assert all(call["refresh"] is False for call in calendar_requests)
                warnings = page.locator('details[aria-label="排期来源提示"]')
                assert not warnings.evaluate("element => element.open")
                assert not warnings.get_by_text("TVmaze 暂不可用，已保留本周缓存", exact=True).is_visible()
                warnings.locator("summary").click()
                assert warnings.get_by_text("TVmaze 暂不可用，已保留本周缓存", exact=True).is_visible()
                warnings.locator("summary").click()

                # Explicit refresh sends refresh=1 and keeps the old cards visible.
                calendar_state["refreshing"] = True
                with page.expect_response(lambda response: "/api/discovery?refresh=1" in response.url) as forced_calendar:
                    page.get_by_role("button", name="刷新", exact=True).click()
                assert forced_calendar.value.json()["data"]["refreshing"]
                assert calendar_requests[-1] == {"background": True, "refresh": True}
                assert page.get_by_role("heading", name="1. 国漫周更测试").is_visible()
                page.locator("a.nav-link").filter(has_text="任务列表").click()
                page.wait_for_function("!app.discoveryLoading && app.activeTab !== 'discovery'")
                requests_away = len(calendar_requests)
                page.wait_for_timeout(2300)
                assert len(calendar_requests) == requests_away, "calendar kept polling away from its tab"
                calendar_state.update(refreshing=False, note="返回页面后的最新排期")
                page.get_by_role("link", name="热门追更").click()
                page.get_by_text("返回页面后的最新排期", exact=True).wait_for()

                # A failed snapshot cannot clear cached cards or subscription errors.
                page.evaluate("app.discoveryError = '订阅验证仍待完成'")
                def unavailable_calendar(route):
                    route.fulfill(status=503, json={"success": False, "message": "排期暂时不可用（测试）"})
                page.route("**/api/discovery?refresh=1", unavailable_calendar)
                page.get_by_role("button", name="刷新", exact=True).click()
                page.wait_for_function("!app.discoveryLoading && !!app.discoveryLoadError")
                assert page.get_by_role("heading", name="1. 国漫周更测试").is_visible()
                assert page.get_by_text("订阅验证仍待完成", exact=True).is_visible()
                warnings.locator("summary").click()
                assert warnings.get_by_text("排期暂时不可用（测试）", exact=True).is_visible()
                page.unroute("**/api/discovery?refresh=1", unavailable_calendar)
                page.evaluate("app.discoveryError = ''; app.loadDiscovery()")
                page.wait_for_function("!app.discoveryLoading && !app.discoveryLoadError")
                page.get_by_text("Bilibili · 1 部", exact=False).wait_for()
                page.get_by_role("button", name="电视剧", exact=True).click()
                assert cards.locator("h4").all_text_contents() == ["1. 电视剧测试"]
                page.get_by_role("button", name="动漫", exact=True).click()
                for weekday, title in (("周三", "1. 失败番剧"), ("周四", "1. 国漫第二季")):
                    page.get_by_role("button", name=weekday, exact=True).click()
                    assert cards.locator("h4").all_text_contents() == [title]
                    assert not empty_day.count()
                page.get_by_role("button", name="周一", exact=True).click()
                page.get_by_role("heading", name="1. 测试动漫").wait_for()
                assert page.get_by_role("group", name="更新星期").get_by_role("button").count() == 7
                page.screenshot(path=str(output / "discovery-desktop.png"), full_page=True)
                page.wait_for_function("!app.configModified")
                page.wait_for_function("!app.runsLoading")
                hold_list.set()
                page.evaluate("void app.refreshRuns()")
                assert list_started.wait(5)
                cards.filter(has_text="测试动漫").get_by_role("button", name="一键订阅并转存").click()
                page.wait_for_function("app.backgroundRun && !app.runRequestPending")
                release_list.set()
                page.wait_for_function("!app.runsLoading")
                assert page.evaluate("app.backgroundRun.discovery_id") == "bangumi:123"
                assert page.evaluate("app.activeTab") == "discovery"
                assert page.locator("#logModal").count() == 0
                assert runs == [{"discovery_id": "bangumi:123"}]
                assert len(web.Config.read_json(web.CONFIG_PATH)["tasklist"]) == 1
                page.get_by_role("button", name="查看日志", exact=True).click()
                page.get_by_text("当前来源：", exact=False).wait_for()
                assert "Meijusou" in page.locator("section[aria-labelledby='runs-heading']").inner_text()
                page.get_by_label("运行日志内容").filter(has_text="第 2 集").wait_for()
                # Browser refresh must restore the active job and its incremental log.
                page.reload()
                page.locator("a.nav-link").filter(has_text="运行日志").click()
                page.get_by_label("运行日志内容").filter(has_text="第 2 集").wait_for()
                assert len(runs) == 1
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                page.screenshot(path=str(output / "runs-mobile.png"), full_page=True)
                page.set_viewport_size({"width": 1440, "height": 1000})
                finish_run()
                page.wait_for_function("!app.backgroundRun && app.formData.tasklist.some(task => task.resource_id === 'bangumi:123')")
                page.get_by_label("运行日志内容").filter(has_text="Aria2 已接收").wait_for()
                download_results.append(dict(id="0123456789abcdef", name="示例.S01E115.mp4", direct=False,
                                             state="recovered"))
                page.wait_for_function("!app.runsLoading")
                page.evaluate("app.refreshRuns()")
                outcomes = page.locator("#run-download-results")
                outcomes.get_by_text("HTTPS 恢复完成，校验通过", exact=True).wait_for()
                assert "GID 尾号 bcdef" in outcomes.inner_text()
                assert page.get_by_label("运行日志内容").inner_text().count("Aria2 已接收") == 1
                download_results.clear()
                saved = web.Config.read_json(web.CONFIG_PATH)
                assert len(saved["tasklist"]) == 2 and "NEVER_SAVE" not in json.dumps(saved)
                assert page.locator("#run-retention-days").input_value() == "7"
                page.locator("#run-retention-days").fill("30")
                with page.expect_response(lambda response: urlsplit(response.url).path == "/update") as retention:
                    page.get_by_role("button", name="保存设置", exact=True).click()
                assert retention.value.json()["success"]
                page.wait_for_function("!app.configModified")
                assert web.Config.read_json(web.CONFIG_PATH)["run_history"]["retention_days"] == 30
                assert len(web.Config.read_json(web.CONFIG_PATH)["tasklist"]) == 2
                page.screenshot(path=str(output / "runs-desktop.png"), full_page=True)
                page.get_by_role("link", name="热门追更").click()
                page.get_by_role("button", name="动漫", exact=True).click()
                page.get_by_role("button", name="周一", exact=True).click()
                page.get_by_role("button", name="已订阅", exact=True).wait_for()
                assert page.get_by_role("button", name="已订阅", exact=True).is_disabled()
                page.get_by_role("button", name="周三", exact=True).click()
                page.get_by_role("button", name="一键订阅并转存").click()
                page.wait_for_function("app.backgroundRun && !app.runRequestPending")
                finish_run()
                page.get_by_role("button", name="查看日志", exact=True).click()
                page.get_by_label("运行日志内容").filter(has_text="未找到可验证的视频资源").wait_for()
                assert len(web.Config.read_json(web.CONFIG_PATH)["tasklist"]) == 2
                assert page.locator("#run-history option").count() == 2
                # Previous completed runs remain readable without repeating a transfer.
                page.locator("#run-history").select_option(records[1]["id"])
                page.get_by_label("运行日志内容").filter(has_text="测试转存完成").wait_for()
                page.wait_for_function("!app.runsLoading")
                extra_lines.append("追加日志")
                hold_detail.set()
                page.evaluate("void app.refreshRuns()")
                assert detail_started.wait(5)
                page.locator("#run-history").select_option(records[0]["id"])
                page.locator("#run-history").select_option(records[1]["id"])
                release_detail.set()
                page.get_by_label("运行日志内容").filter(has_text="追加日志").wait_for()
                assert "正在查询站内来源" in page.get_by_label("运行日志内容").inner_text()
                # Expiry at either request must preserve the selected ID and unsaved edits.
                def expired_session(route):
                    route.fulfill(status=401, json={"success": False, "message": "未登录"})

                page.locator("#run-retention-days").fill("31")
                for endpoint in ("**/api/runs", f"**/api/runs/{records[1]['id']}?*"):
                    page.route(endpoint, expired_session)
                    page.evaluate("app.refreshRuns()")
                    login = page.get_by_role("link", name="重新登录（新标签页）")
                    login.wait_for()
                    assert login.get_attribute("href") == "/login" and login.get_attribute("target") == "_blank"
                    assert not page.get_by_label("运行日志内容").count()
                    assert not page.get_by_text("暂无运行记录", exact=False).count()
                    page.unroute(endpoint, expired_session)
                    page.evaluate("window.dispatchEvent(new Event('focus'))")
                    page.get_by_label("运行日志内容").filter(has_text="追加日志").wait_for()
                    assert page.locator("#run-history").input_value() == records[1]["id"]
                    assert page.locator("#run-retention-days").input_value() == "31"
                page.locator("#run-retention-days").fill("30")
                page.get_by_role("button", name="保存设置", exact=True).click()
                page.wait_for_function("!app.configModified")
                assert len(runs) == 2
                page.get_by_role("link", name="热门追更").click()
                page.get_by_role("button", name="周二", exact=True).click()
                assert empty_day.count() == 1 and not cards.count()
                page.set_viewport_size({"width": 390, "height": 844})
                page.get_by_role("button", name="周一", exact=True).click()
                page.screenshot(path=str(output / "discovery-mobile.png"), full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                page.set_viewport_size({"width": 1440, "height": 1000})

                # Saving the global toggle must refresh an existing subscription before its next run.
                assert page.evaluate("app.formData.tasklist.find(task => task.resource_id === 'bangumi:123').addition.aria2.auto_download") is False
                page.locator("a.nav-link").filter(has_text="系统配置").click()
                page.locator('[data-target="#collapse_aria2"]').click()
                for key, value in {"host_port": "192.0.2.1:6800", "secret": "ui-test-only-secret", "dir": "/Downloads"}.items():
                    page.locator("#collapse_aria2 .form-group").filter(
                        has=page.get_by_text(key, exact=True)
                    ).locator("input").fill(value)
                page.locator("#discovery-download").check()
                page.evaluate("app.formData.tasklist.find(task => task.resource_id === 'bangumi:123').runweek = [2]")
                with page.expect_response(lambda response: response.url.endswith("/update")
                                          and response.request.method == "POST") as saved_response:
                    page.locator('button[data-original-title="保存 CTRL+S"], button[title="保存 CTRL+S"]').click()
                assert saved_response.value.json()["success"]
                page.wait_for_function("""() => {
                    const task = app.formData.tasklist.find(task => task.resource_id === 'bangumi:123');
                    return !app.configModified && task.addition.aria2.auto_download
                        && task.addition.aria2.download_subdir && task.addition.aria2.download_existing;
                }""")
                page.locator("a.nav-link").filter(has_text="任务列表").click()
                page.locator(".task").filter(has_text="测试动漫").get_by_role(
                    "button", name="换源运行", exact=True
                ).click()
                page.wait_for_function("app.backgroundRun && !app.submittingTasks.length")
                assert len(runs) == 3 and runs[2]["require_saved"] is True
                retry = runs[2]["tasklist"][0]
                assert retry["resource_id"] == "bangumi:123"
                assert "runweek" not in retry and "enddate" not in retry
                scheduled_week = web.Config.read_json(web.CONFIG_PATH)["tasklist"][1]["runweek"]
                assert scheduled_week == [2]
                assert page.evaluate("app.formData.tasklist.find(task => task.resource_id === 'bangumi:123').runweek") == scheduled_week
                assert retry["addition"]["aria2"] == {
                    "auto_download": True, "download_subdir": True, "download_existing": True,
                    "save_path": "cartoon",
                }
                assert "ui-test-only-secret" not in json.dumps(runs)
                finish_run()
                page.wait_for_function("!app.backgroundRun")

                row = page.locator(".task").filter(has_text="测试动漫")
                assert page.locator(".task").filter(has_text="已有任务").get_by_role("button", name="运行原链接").is_disabled()
                row.get_by_role("button", name="运行原链接", exact=True).click()
                page.wait_for_function("app.backgroundRun && !app.submittingTasks.length")
                assert runs[-1] == {"tasklist": [retry], "source_mode": "original", "require_saved": True}
                assert retry["shareurl"]
                assert row.get_by_role("button", name="运行原链接").is_disabled()
                page.locator("a.nav-link").filter(has_text="运行日志").click()
                assert "运行原链接" in page.locator("#run-history option:checked").inner_text()
                finish_run()
                page.wait_for_function("!app.backgroundRun")
                page.get_by_role("link", name="任务列表").click()

                # Running everything passes no task overrides, preserving saved weekdays.
                page.wait_for_function("!app.configModified")
                page.locator('button[data-original-title$="CTRL+R"], button[title$="CTRL+R"]').click()
                page.wait_for_function("app.backgroundRun && !app.runRequestPending")
                assert runs[-1] == {}
                assert web.Config.read_json(web.CONFIG_PATH)["tasklist"][1]["runweek"] == scheduled_week
                finish_run()
                page.wait_for_function("!app.backgroundRun")

                page.locator("a.nav-link").filter(has_text="任务列表").click()
                page.locator('[data-target="#collapse_0"]').click()
                page.locator('input[name="taskname[]"]').first.fill("测试搜索")
                page.get_by_text("PanSou: 搜索源暂时不可用", exact=True).wait_for()
                # A running subscription must not disable other calendar cards.
                page.reload()
                page.locator("a.nav-link").filter(has_text="运行日志").click()
                page.get_by_role("button", name="取消查找", exact=True).click()
                page.wait_for_function("!app.pendingSubscriptions.length")
                page.locator("a.nav-link").filter(has_text="热门追更").click()
                page.get_by_role("button", name="周一", exact=True).click()
                cards.filter(has_text="国漫周更测试").get_by_role("button", name="一键订阅并转存").click()
                page.wait_for_function("app.backgroundRun && !app.runRequestPending")
                assert runs[-1] == {"discovery_id": "bilibili:123"}
                page.get_by_role("button", name="周三", exact=True).click()
                page.get_by_role("button", name="加入订阅队列", exact=True).click()
                page.wait_for_function("app.queuedRuns.length === 1 && !app.runRequestPending")
                page.get_by_role("button", name="排队中", exact=True).wait_for()
                assert page.get_by_role("button", name="排队中", exact=True).is_disabled()
                page.locator("a.nav-link").filter(has_text="运行日志").click()
                page.get_by_role("heading", name="运行队列（1）", exact=True).wait_for()
                page.reload()
                page.locator("a.nav-link").filter(has_text="运行日志").click()
                page.get_by_role("heading", name="运行队列（1）", exact=True).wait_for()
                # Recovery progress is derived from complete log lines, including legacy runs.
                recovery = dict(records[0], id="f" * 32, trigger="https_recovery", task="HTTPS 下载恢复",
                                status="running", stage="download", discovery_id="", query="示例.mp4")
                records.insert(0, recovery)
                recovery_lines.append("已下载 0%")
                page.wait_for_function("!app.runsLoading")
                page.evaluate("app.refreshRuns()")
                page.locator("#run-history").select_option(recovery["id"])
                assert page.locator("#run-history option:checked").inner_text().count("HTTPS 下载恢复") == 1
                bar = page.get_by_role("progressbar", name="HTTPS 文件接收进度")
                bar.wait_for()
                assert bar.get_attribute("aria-valuenow") == "0"
                assert page.evaluate("!!app.transferRun")
                for other in records[1:]:
                    if other["status"] in ("queued", "running"):
                        other["status"] = "succeeded"
                page.evaluate("app.refreshRuns()")
                page.wait_for_function("!app.transferRun && app.backgroundRun?.trigger === 'https_recovery'")
                recovery_lines.extend(["已下载 0.23% · 6.77 MiB / 2893.13 MiB · 125.5 KiB/s", "已下载 99% · 残缺"])
                page.evaluate("app.refreshRuns()")
                view = page.locator("#https-recovery-progress")
                view.get_by_text("125.5 KiB/s").wait_for()
                assert "6.77 MiB / 2893.13 MiB" in view.inner_text()
                assert bar.get_attribute("aria-valuenow") == "0.23"
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                recovery_lines.append("已下载 100% · 2893.13 MiB / 2893.13 MiB · 2020.0 KiB/s")
                page.evaluate("app.refreshRuns()")
                view.get_by_text("正在核对文件", exact=False).wait_for()
                assert "已保存" not in view.inner_text()
                recovery_lines.append("HTTPS 下载恢复：已通过大小和整文件校验，已保存到 /downloads/cartoon/示例.mp4")
                recovery.update(status="succeeded", stage="finish", query="")
                page.evaluate("app.refreshRuns()")
                view.get_by_text("文件已保存", exact=False).wait_for()
                assert "已下载 0%" in page.get_by_label("运行日志内容").inner_text()
                direct = dict(recovery, id="e" * 32, source="HTTPS 直下", query="示例.mp4")
                records.insert(0, direct)
                recovery_lines[-1] = "HTTPS 直下：已通过大小和整文件校验，已保存到 /downloads/cartoon/示例.mp4"
                page.wait_for_function("!app.runsLoading")
                page.evaluate("app.refreshRuns()")
                page.locator("#run-history").select_option(direct["id"])
                assert "HTTPS 直下" in page.locator("#run-history option:checked").inner_text()
                view.get_by_text("文件已保存", exact=False).wait_for()
                page.get_by_text("本文件由主程序直接下载", exact=False).wait_for()
                assert not errors, errors
                browser.close()
            print("UI smoke passed: merged animation sources, separate TV dramas, weekday filtering and empty days, original subscription IDs, cached and refreshed calendars, subscription queue, task controls, mobile, run history and settings")
        finally:
            if errors:
                print("Browser errors:", errors)
            server.shutdown()
            worker.join(timeout=5)


if __name__ == "__main__":
    main()
