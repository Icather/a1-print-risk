"""Run the local review page in a disposable browser profile against a synthetic library."""

import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from a1risk import dashboard, privacy
from a1risk.store import open_store


def check(browser, root):
    with open_store(root) as db:
        db.record_run("offline", {"id": 1, "status": "completed"})
    calls, dialogs, errors = [], [], []

    def discover(*_args, **_kwargs):
        return dict(running=not privacy.paused(root), cloud=False, paused=privacy.paused(root),
                    host="离线样机", stage="ready", choices=[], video_enabled=False)

    def handle(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()

    with patch.object(dashboard.desktop, "discover", discover), dashboard.serve(root) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        page = browser.new_page(viewport={"width": 1280, "height": 840})
        page.set_default_timeout(5000)
        page.on("dialog", handle)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: calls.append(request.url.split("/api/")[-1])
                if "/api/" in request.url else None)
        try:
            page.goto(server.url)
            page.locator("#noVideoNote").wait_for(state="visible")
            page.locator('[data-label="visibly_complete"]').click()
            page.locator("#current").filter(has_text="外观完成").wait_for()
            assert calls.count("review") == 1 and not dialogs
            page.locator("#editLayers").click()
            page.locator(".layer-panel input").first.fill("8")
            page.locator(".layer-issue-grid").get_by_text("翘边", exact=True).click()
            page.get_by_role("button", name="添加一条标注").click()
            page.locator(".layer-panel input").first.fill("42")
            for issue in ("错层", "欠挤出"):
                page.locator(".layer-issue-grid").get_by_text(issue, exact=True).click()
            assert "主标注" not in page.locator("#dialog").inner_text()
            page.get_by_role("button", name="保存分层标注").click()
            page.locator("#dialog").wait_for(state="hidden")
            page.locator("#layerSummary").filter(has_text="翘边").wait_for()
            page.reload()
            page.locator("#layerSummary").filter(has_text="欠挤出").wait_for()
            items = page.locator("#layerSummary li").all_inner_texts()
            assert len(items) == 2 and "翘边" in items[0] and "第 8 层" in items[0], items
            assert all(word in items[1] for word in ("第 42 层", "错层", "欠挤出")), items
            with open_store(root) as db:
                from a1risk.ai_records import summary
                assert summary(db)["issue_counts"] == {"warp": 1, "shift": 1, "underextrusion": 1}
            assert calls.count("review") == 2 and not dialogs
            page.locator("#pair").click()
            page.get_by_role("button", name="停止设备采集").click()
            page.locator("#dialog").wait_for(state="hidden")
            assert calls.count("stop") == 1 and privacy.paused(root)
            assert not errors and not dialogs, (errors, dialogs)
            page.locator('[data-label="unknown"]').click()
            assert len(dialogs) == 1 and "清除" in dialogs[0]
            assert calls.count("review") == 2 and page.locator("#layerSummary").is_visible()
            print("PASS 2 次明确提交，停止采集 1 次，重复弹窗 0 次。取消清除标注后保留问题和层号。")
        finally:
            page.close()
            server.shutdown()
            thread.join(5)


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--browser", type=str, help="Local Chromium or Edge executable")
    with TemporaryDirectory() as folder, sync_playwright() as p:
        instance = p.chromium.launch(executable_path=args.parse_args().browser, headless=True)
        try:
            check(instance, Path(folder).resolve())
        finally:
            instance.close()
