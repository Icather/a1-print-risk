"""Run the local review page in a disposable browser profile against a synthetic library."""

import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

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
            page.get_by_role("button", name="添加一条标注").click()
            assert page.locator(".layer-entry").count() == 1
            page.locator(".layer-panel input").first.fill("8")
            page.locator(".layer-issue-grid").get_by_text("翘边", exact=True).click()
            page.get_by_role("button", name="添加一条标注").click()
            page.get_by_role("button", name="添加一条标注").click()
            assert page.locator(".layer-entry").count() == 2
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


def check_recording(browser, root):
    host = "192.0.2.17"
    certificate = "模拟证书.cer"
    recorder = dict(running=False, cloud=False, host=host, ca=certificate, paired_lan=True,
                    stage="ready", choices=[], watch=False, video_enabled=False)
    launches = []
    connect_requests = []
    release = threading.Event()
    fail = False

    def discover(*_args, **_kwargs):
        return dict(recorder, paused=privacy.paused(root))

    def start(active_root, address, code, *, certificate="", watch=True, video=True):
        assert active_root == root
        launches.append((address, code, certificate, watch, video))
        if len(launches) == 1 and not release.wait(8):
            raise AssertionError("第一个模拟启动未收到释放信号")
        if fail:
            raise ValueError("模拟设备拒绝连接")
        with open_store(root) as store:
            privacy.resume(store)
        recorder["running"] = True
        return {"host": address}

    with (patch.object(dashboard.desktop, "discover", discover),
          patch.object(dashboard.desktop, "start", start), dashboard.serve(root) as server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.on("request", lambda request: connect_requests.append(request.post_data_json)
                if request.url.endswith("/api/connect") else None)
        record, dialog = page.locator("#record"), page.locator("#dialog")
        try:
            page.goto(server.url)
            expect(record).to_have_text("记录已关 · 点击开启")
            expect(page.locator("#start")).to_have_text("开启本机记录")
            expect(page.locator("#pair")).to_have_text("连接设置")
            with page.expect_request("**/api/connect") as request:
                page.locator("#start").click()
            assert request.value.post_data_json == {"resume": True, "host": host}
            expect(page.locator("#start")).to_have_attribute("aria-busy", "true")
            record.click()
            page.locator("#pair").click()
            expect(dialog).to_be_hidden()
            release.set()
            expect(record).to_have_text("记录已开 · 点击关闭")
            assert launches == [(host, "", certificate, False, False)]
            assert len(connect_requests) == 1

            record.click()
            expect(record).to_have_text("正在停止…")
            expect(record).to_be_disabled()
            assert privacy.paused(root)
            recorder["running"] = False
            page.reload()
            expect(record).to_have_text("记录已关 · 点击开启")
            assert len(launches) == 1 and privacy.paused(root)

            page.locator("#pair").click()
            expect(dialog.get_by_label("打印机 IP")).to_have_value(host)
            expect(dialog.get_by_role("button", name="验证并开始采集")).to_be_visible()
            page.locator("#close").click()
            assert len(launches) == 1

            fail = True
            with page.expect_response("**/api/connect") as response:
                record.click()
            assert response.value.status == 400
            expect(page.locator("#toast")).to_have_text("模拟设备拒绝连接")
            expect(dialog).to_be_hidden()
            assert launches[-1] == (host, "", certificate, False, False)
            assert len(launches) == 2 and privacy.paused(root)

            fail = False
            record.click()
            expect(record).to_have_text("记录已开 · 点击关闭")
            assert len(launches) == 3 and not privacy.paused(root)

            recorder["running"] = False
            page.reload()
            expect(record).to_have_text("记录已关 · 点击开启")
            recorder["host"] = "192.0.2.18"
            with page.expect_response("**/api/connect") as response:
                record.click()
            assert response.value.status == 400 and len(launches) == 3
            expect(page.locator("#toast")).to_have_text("配对或记录状态已变化，请刷新后重试。")

            recorder.update(host=host, paired_lan=False, ca="")
            page.reload()
            expect(record).to_have_text("记录已关 · 点击开启")
            record.click()
            expect(dialog.get_by_label("打印机 IP")).to_have_value(host)
            access_code = dialog.get_by_label("局域网访问码（已配对可留空）")
            expect(access_code).to_be_visible()
            assert len(launches) == 3
            access_code.fill("ABCD1234")
            dialog.get_by_label("有延时录像时一并归档").check()
            dialog.get_by_role("button", name="验证并开始采集").click()
            expect(record).to_have_text("记录已开 · 点击关闭")
            expect(dialog).to_be_hidden()
            assert launches[-1] == (host, "ABCD1234", "", True, True) and len(launches) == 4

            recorder.update(running=False, cloud=True)
            page.reload()
            expect(record).to_have_text("记录已关 · 点击开启")
            record.click()
            expect(dialog.get_by_text("请从桌面版开启此账号设备的记录。", exact=True)).to_be_visible()
            assert len(launches) == 4
            print("PASS 已配对的双入口单击恢复，保留切片监听和录像设置，覆盖重复点击、失败重试、停止、未配对与云端。")
        finally:
            release.set()
            page.close()
            server.shutdown()
            thread.join(5)


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--browser", type=str, help="Local Chromium or Edge executable")
    with TemporaryDirectory() as folder, sync_playwright() as p:
        instance = p.chromium.launch(executable_path=args.parse_args().browser, headless=True)
        try:
            check(instance, Path(folder).resolve() / "review")
            check_recording(instance, Path(folder).resolve() / "recording")
        finally:
            instance.close()
