"""Optional offline UI check for manual task queueing. Requires Playwright."""
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from ui_download_review_smoke import open_offline_page


def check_queue(browser):
    tasks = [dict(taskname=f"任务{name}", shareurl=f"https://test.invalid/s/{name}",
                  savepath=f"/test/{name}", addition={}) for name in "ABC"]
    records, posts, held = [], [], []

    def runs(route):
        if route.request.method == "GET":
            return route.fulfill(json={"success": True, "data": records[::-1]})
        body = route.request.post_data_json
        posts.append(body)
        name = body["tasklist"][0]["taskname"]
        index = [task["taskname"] for task in tasks].index(name)
        trigger = "manual_original" if body.get("source_mode") == "original" else "manual"
        record = dict(id=f"{index + 1:032x}", task=name, task_name=name, task_index=index, trigger=trigger,
                      created_at=f"2026-11-08T12:00:0{index}+08:00", status="queued" if records else "running")
        records.append(record)
        if index == 0:
            held.append(route)
        else:
            route.fulfill(status=202, json={"success": True, "data": record})

    def detail(route):
        selected = urlsplit(route.request.url).path.split("/")[-1]
        record = next(item for item in records if item["id"] == selected)
        route.fulfill(json={"success": True, "data": dict(record, cursor=0, logs=[])})

    page, errors = open_offline_page(browser, config={"tasklist": tasks}, routes={
        "**/api/runs": runs, "**/api/runs/*": detail,
    })
    rows = page.locator(".task")
    assert rows.count() == 3

    def check_actions(active):
        assert page.evaluate("app.activeTab") == "tasklist"
        for i in range(len(tasks)):
            actions = rows.nth(i).locator('button[title*="运行"]')
            assert actions.count() == 2, (errors, rows.nth(i).inner_text())
            for action in actions.all():
                assert action.is_disabled() == (i in active), (i, active, action.inner_text())

    check_actions(set())
    for i, action in enumerate(("换源运行", "运行原链接", "换源运行")):
        rows.nth(i).get_by_role("button", name=action).click()
        check_actions(set(range(i + 1)))

    # B and C can be clicked before A's response, but must reach the server in order.
    assert len(posts) == 1
    held.pop().fulfill(status=202, json={"success": True, "data": records[0]})
    page.wait_for_function("!app.submittingTasks.length && !app.runsLoading")
    assert len(posts) == 3
    for i, body in enumerate(posts):
        assert len(body["tasklist"]) == 1 and body["tasklist"][0]["taskname"] == tasks[i]["taskname"]
        assert body["require_saved"] is True
        assert (body.get("source_mode") == "original") == (i == 1)
    check_actions({0, 1, 2})
    assert "换源 · 运行中" in rows.nth(0).inner_text()
    assert "原链接 · 排队中 · 第 1 位" in rows.nth(1).inner_text()
    assert "换源 · 排队中 · 第 2 位" in rows.nth(2).inner_text()
    assert page.evaluate("app.queuedRuns.map(run => run.task_name)") == ["任务B", "任务C"]
    for i in range(3):
        records[i]["status"] = "succeeded"
        if i < 2:
            records[i + 1].update(status="running", task="正在签到")
        with page.expect_response("**/api/runs"):
            page.clock.fast_forward(2500)
        page.wait_for_function("i => !app.runsLoading && !app.manualRuns[i]", arg=i)
        check_actions(set(range(i + 1, 3)))
        if i < 2:
            assert "运行中" in rows.nth(i + 1).inner_text()
    assert not errors and len(posts) == 3, (errors, posts)
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        check_queue(browser)
        browser.close()
    print("Offline manual queue UI passed")
