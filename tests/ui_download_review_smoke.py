"""Optional offline UI check. Run python tests/ui_download_review_smoke.py with Playwright."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


APP = Path(__file__).resolve().parents[1] / "app"


def open_offline_page(browser, *, config=None, routes=None):
    """Render the local Vue template with in-memory responses and no server or config file."""
    page = browser.new_page(viewport={"width": 1440, "height": 960}, service_workers="block")
    page.set_default_timeout(5000)
    page.clock.install()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    template = (APP / "templates" / "index.html").read_text(encoding="utf-8")
    template = template.replace("[[ version ]]", "dev").replace("[[ plugin_flags ]]", "")
    data = {"cookie": [], "tasklist": [], "task_plugins_config_default": {}, "config_revision": "test",
            "magic_regex": {}, **(config or {})}
    defaults = {"/data": data, "/api/runs": [], "/api/discovery/pending": [],
                "/api/telegram/web/status": {"available": False, "authorized": False}}

    def offline(route):
        url = urlsplit(route.request.url)
        if route.request.method == "GET":
            if url.hostname == "api.github.com":
                return route.fulfill(json=[{"name": "dev"}])
            if url.hostname == "test.invalid":
                if url.path == "/":
                    return route.fulfill(content_type="text/html; charset=utf-8", body=template)
                asset = (APP / url.path.lstrip("/")).resolve()
                if asset.is_relative_to(APP / "static") and asset.is_file():
                    return route.fulfill(path=asset)
                if url.path in defaults:
                    return route.fulfill(json={"success": True, "data": defaults[url.path]})
        errors.append(f"Unexpected request {route.request.method} {url.path}")
        return route.abort()

    page.route("**/*", offline)
    for pattern, handler in (routes or {}).items():
        page.route(pattern, handler)
    page.goto("http://test.invalid/")
    page.wait_for_function("typeof app !== 'undefined' && app.formData.config_revision && !app.runsLoading")
    return page, errors


def check_review(browser):
    run = dict(id="1" * 32, task="下载复核", status="succeeded", trigger="downloads",
               created_at="2026-11-08T12:00:00+08:00")
    other = dict(run, id="2" * 32, task="其他任务", trigger="manual")
    mib = 1024 ** 2
    states = ("stalled", "active", "idle", "waiting", "unknown", "paused", "pending", "recovering",
              "verifying", "failed", "confirmed", "recovered", "cancelled")
    items = [dict(name=f"示例 S01E{i:02}.mkv", task="测试剧集", state=state, transport="aria2",
                  done=None, total=None, speed=None, updated=None, run_id="", note="")
             for i, state in enumerate(states, 1)]
    items[0].update(done=128 * mib, total=512 * mib, speed=0, updated=1794148800,
                    run_id=run["id"], note="连续 5 分钟无进展")
    items[1].update(task="海边", name="Seaside.2026.S01E05.mp4", transport="direct",
                    done=1024 * mib, total=1536 * mib, speed=12 * mib, updated=1794148801)
    items[2].update(done=0, speed=0, connections=0)
    items[4].update(name="LongTitle" * 18 + ".mkv", note="暂时无法读取进度")
    items[7].update(transport="https")
    items.append(dict(items[2], state="active", done=256 * mib, total=2048 * mib, speed=268 * 1024,
                      name="样片.S01E02.mp4", connections=1, connection_limit=4,
                      note="低速且连接数不足，已请求补充连接"))
    items.extend(dict(items[10], name=f"其他 S02E{i:02}.mkv") for i in range(18))
    data = {"items": items, "checked_at": 1794148802, "warning": ""}
    requests, pending = [], []
    status = 200

    def review(route):
        requests.append(route.request.method)
        if status == "pending":
            pending.append(route)
        else:
            route.fulfill(status=status, json={"success": status == 200, "data": data})

    def detail(route):
        record = run if urlsplit(route.request.url).path.endswith(run["id"]) else other
        route.fulfill(json={"success": True, "data": dict(record, cursor=1, logs=[{"text": record["task"]}])})

    page, errors = open_offline_page(browser, routes={
        "**/api/download-review": review,
        "**/api/runs": lambda route: route.fulfill(json={"success": True, "data": [other, run]}),
        "**/api/runs/*": detail,
    })
    nav = page.locator("#sidebarMenu .nav-link")
    labels = [text.strip() for text in nav.all_inner_texts()]
    assert labels[labels.index("运行日志") + 1] == "下载复核"
    assert not requests
    nav.filter(has_text="下载复核").click()
    view = page.locator("#download-review")
    rows = view.get_by_role("listitem")
    rows.first.wait_for()
    assert len(requests) == 1 and rows.count() == 25
    assert not page.locator(".bottom-buttons").count()
    assert "疑似卡住" in rows.first.inner_text() and "0 B/s" in rows.first.inner_text()
    assert rows.first.get_by_role("progressbar").get_attribute("aria-valuenow") == "25"
    assert "HTTPS 直下" in rows.nth(1).inner_text() and "12 MiB/s" in rows.nth(1).inner_text()
    assert "66.6%" in rows.nth(1).inner_text() and "1 GiB / 1.5 GiB" in rows.nth(1).inner_text()
    assert "暂时无速度" in rows.nth(2).inner_text() and "0 B / —" in rows.nth(2).inner_text()
    assert "0 个连接" in rows.nth(2).inner_text() and "上限" not in rows.nth(2).inner_text()
    assert "个连接" not in rows.nth(1).inner_text() and "个连接" not in rows.nth(4).inner_text()
    assert "1 个连接（上限 4）" in rows.nth(13).inner_text()
    assert "已请求补充连接" in rows.nth(13).inner_text() and "268 KiB/s" in rows.nth(13).inner_text()
    assert "状态未知" in rows.nth(4).inner_text() and "HTTPS 恢复" in rows.nth(7).inner_text()
    assert "待确认" in rows.nth(8).inner_text() and "100%" in rows.nth(10).inner_text()
    assert "NaN" not in view.inner_text() and "Invalid Date" not in view.inner_text()
    output = APP.parent / "test-results"
    output.mkdir(exist_ok=True)
    page.screenshot(path=output / "download-review.png", animations="disabled")
    for width in (1024, 768, 390, 320):
        page.set_viewport_size({"width": width, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
        if width == 390:
            page.screenshot(path=output / "download-review-mobile.png", animations="disabled")

    view.get_by_role("button", name="下一页").click()
    assert rows.count() == len(items) - 25
    search = view.get_by_role("searchbox")
    search.fill("seaside")
    assert rows.count() == 1 and "海边" in rows.first.inner_text()
    search.fill("海边")
    assert rows.count() == 1
    search.fill("不存在")
    assert "没有符合筛选条件" in view.inner_text()
    search.clear()
    for label, count in (("需关注", 4), ("处理中", 7), ("已完成", 20), ("已取消", 1), ("全部", 25)):
        view.get_by_role("button", name=label).click()
        assert rows.count() == count
    rows.first.get_by_role("button", name="查看日志").click()
    page.get_by_label("运行日志内容").filter(has_text="下载复核").wait_for()
    assert page.locator("#run-history").input_value() == run["id"]
    assert not page.locator("#sidebarMenu").is_visible()
    count = len(requests)
    page.clock.fast_forward(12000)
    assert len(requests) == count
    page.get_by_role("button", name="查看最新下载状态").click()
    rows.first.wait_for()
    assert not page.locator("#sidebarMenu").is_visible()

    def refresh():
        with page.expect_response("**/api/download-review"):
            view.get_by_role("button", name="刷新").click()
        page.wait_for_function("!app.review.loading")

    status = 500
    refresh()
    assert "上次检查结果" in view.get_by_role("alert").inner_text() and rows.count() == 25
    status = 401
    refresh()
    assert "登录已失效" in view.get_by_role("alert").inner_text() and rows.count() == 0
    count = len(requests)
    page.clock.fast_forward(12000)
    assert len(requests) == count
    status = 200
    data.update(items=[], warning="Aria2 暂不可用")
    refresh()
    assert "暂无下载记录" in view.inner_text() and data["warning"] in view.inner_text()
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable: true, value: true})")
    count = len(requests)
    page.clock.fast_forward(12000)
    assert len(requests) == count
    page.evaluate("delete document.hidden")
    status = "pending"
    with page.expect_request("**/api/download-review"):
        page.clock.fast_forward(12000)
    page.clock.fast_forward(12000)
    assert len(requests) == count + 1 and view.get_by_role("button", name="刷新").is_disabled()
    pending.pop().fulfill(json={"success": True, "data": dict(data, items=items[:1], warning="")})
    rows.first.wait_for()
    assert rows.count() == 1 and not errors and set(requests) == {"GET"}, (errors, requests)
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        check_review(browser)
        browser.close()
    print("Offline download review UI passed")
