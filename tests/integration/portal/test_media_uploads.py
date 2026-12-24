"""Exercise the real Portal dialogs with controlled, delayed media responses."""

import asyncio
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

PORTAL = Path(__file__).resolve().parents[3] / "jiuwen_memory_entry" / "portal"


async def _check_uploads():
    from playwright.async_api import async_playwright, expect

    attempts = []
    finished = {"images": [], "audios": [], "videos": []}
    releases = {key: asyncio.Event() for key in finished}
    started = {key: asyncio.Event() for key in finished}

    async def handle(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/portal/") and "/api/" not in path:
            name = Path(path).name if path != "/portal/" else "index.html"
            if name == "index.html" or name.endswith((".css", ".js")):
                await route.fulfill(path=PORTAL / name)
                return
        result = {}
        if path == "/portal/api/bootstrap":
            result = {"session_token": "test"}
        elif path.endswith("/list"):
            result = {"count": 0, "items": [], "snapshot": "s", "sources": []}
        elif path.endswith("/capabilities"):
            result = {
                "available": True,
                "upload_enabled": True,
                "parse_enabled": True,
                "max_bytes": 10000,
            }
        elif path.endswith("/resources") and route.request.method == "POST":
            result = {"id": "video-test"}
        elif path.endswith("/video-test/ingest"):
            started["videos"].set()
            await releases["videos"].wait()
            result = {"parse_state": "succeeded"}
        elif path.endswith("/resources"):
            result = {"count": 0, "items": []}
        elif "/uploads/" in path or path.endswith("/memories"):
            kind = path.split("/")[2].removeprefix("portal-")
            items = finished.get(kind)
            start = started.get(kind)
            release = releases.get(kind)
            if items is None or start is None or release is None:
                raise AssertionError(f"Unexpected media route: {path}")
            if "/uploads/" in path:
                if route.request.post_data_buffer == b"retry":
                    attempts.append(path)
                    if len(attempts) == 1:
                        await route.fulfill(status=429, json={"message": "busy"})
                        return
                start.set()
                await release.wait()
                items.append(
                    {
                        "id": f"{kind}-{len(items)}",
                        "segments": [{"content": "saved " + kind}],
                        "system_metadata": {"media_revision": "1"},
                        "tags": [],
                    }
                )
            result = {"items": items, "count": len(items)}
        await route.fulfill(json=result)

    async with async_playwright() as driver:
        try:
            browser = await driver.chromium.launch(
                headless=True,
                channel="msedge" if sys.platform == "win32" else None,
            )
        except Exception as exc:
            pytest.skip(f"Chromium unavailable: {type(exc).__name__}")
        try:
            page = await browser.new_page(locale="zh-CN")
            page.set_default_timeout(8000)
            await page.route("**/*", handle)
            await page.goto("http://127.0.0.1/portal/#access=test")
            await page.locator("#tab-memories").click()
            add = page.get_by_role("button", name="＋ 添加文件")
            dialog = page.locator('dialog[aria-labelledby="media-upload-title"]')
            files = (("images", "test.png"), ("audios", "test.wav"), ("videos", "test.mp4"))
            for kind, name in files:
                await add.click()
                await page.locator('input[type=file][accept*=".m4a"]').set_input_files(
                    {
                        "name": name,
                        "mimeType": "application/octet-stream",
                        "buffer": b"mock",
                    }
                )
                await dialog.get_by_role("button", name="上传并处理").click()
                upload_started = started.get(kind)
                assert upload_started is not None, f"Unknown upload type: {kind}"
                await asyncio.wait_for(upload_started.wait(), timeout=5)
                await expect(dialog).not_to_be_visible()
                await expect(page.locator(".media-transfer").filter(has_text=name)).to_be_visible()
                await expect(add).to_be_enabled()

            await page.locator("#tab-overview").click()
            releases["audios"].set()
            releases["videos"].set()
            await page.locator("#tab-memories").click()
            await page.locator("#topic-multimodal").click()
            await expect(page.locator("#audio-memories .video-grid")).to_contain_text(
                "saved audios"
            )
            await expect(page.locator("#audio-memories .media-transfer")).to_have_count(0)
            await add.click()
            releases["images"].set()
            await expect(page.locator("#image-memories .video-grid")).to_contain_text(
                "saved images"
            )
            await expect(page.locator(".media-transfer")).to_have_count(0)
            await expect(dialog).to_be_visible()
            await page.keyboard.press("Escape")
            await expect(dialog).not_to_be_visible()
            await add.click()
            await page.locator('input[type=file][accept*=".m4a"]').set_input_files(
                {
                    "name": "retry.wav",
                    "mimeType": "audio/wav",
                    "buffer": b"retry",
                }
            )
            await dialog.get_by_role("button", name="上传并处理").click()
            failure = page.locator("#audio-memories .media-transfer")
            await expect(failure).to_contain_text("busy")
            started["audios"].clear()
            releases["audios"].clear()
            await failure.get_by_role("button", name="重试").click()
            await asyncio.wait_for(started["audios"].wait(), timeout=5)
            audio_cards = page.locator("#audio-memories .video-grid article")
            await audio_cards.click(position={"x": 6, "y": 6})
            detail = page.locator('dialog[aria-labelledby="audio-detail-title"]')
            await expect(detail).to_be_visible()
            releases["audios"].set()
            await expect(failure).to_have_count(0)
            await expect(detail).to_be_visible()
            await page.keyboard.press("Escape")
            await expect(audio_cards).to_have_count(2)
            assert len(attempts) == 2 and attempts[0] == attempts[1]
        finally:
            for event in releases.values():
                event.set()
            await browser.close()


@pytest.mark.integration
def test_media_dialog_closes_before_results_and_stays_independent():
    pytest.importorskip("playwright.async_api")
    asyncio.run(_check_uploads())
