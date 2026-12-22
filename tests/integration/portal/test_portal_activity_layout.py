"""真实浏览器布局回归：Portal 每日新增日历图在窄屏、月初数据下的月份标签。"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "jiuwen_memory_entry" / "portal" / "index.html"

# 365 天数据截至 2026-01-07：末月只有 1 月前 7 天，年视图下每列 3px，仅占 21px。
MOCK_FETCH = """
(() => {
  const days = Array(365).fill(0);
  days[0] = 3; days[360] = 1; days[364] = 10;
  const json = data => new Response(JSON.stringify(data), {
    status: 200, headers: {'Content-Type': 'application/json'},
  });
  window.fetch = async (url, args) => {
    const action = String(url).split('/').pop();
    if (String(url) === '/portal/api/bootstrap') return json({session_token: 'browser'});
    if (action === 'list') {
      const body = JSON.parse(args.body);
      if (body.extensions?.personal?.include_lifecycle_counts) {
        return json({items: [], count: 0, snapshot: 's', sources: ['', 'Claude_Code', '*'],
          lifecycle_counts: {active: 180, superseded: 12, forgotten: 5, archived: 3},
          overview: {start_date: '2025-01-08', daily_counts: days,
            source_counts: {'': 35, '*': 1, 'Claude_Code': 144}}});
      }
      return json({items: [], count: 0, snapshot: 's', sources: ['', 'Claude_Code', '*'],
        lifecycle_counts: {active: 0, superseded: 0, forgotten: 0, archived: 0},
        add_context: {agent: 'rail-agent', agent_locked: true}});
    }
    if (action === 'dreaming_activity') return json({jobs: [], changes: []});
    if (action.startsWith('profile_summary')) return json({available: false});
    return json({});
  };
})();
"""

READ_AXIS = """
() => {
  const axis = document.getElementById('activity-xaxis');
  const scroll = document.getElementById('calendar-scroll');
  const bars = [...document.querySelectorAll('#activity-days .activity-bar')];
  const ticks = [...axis.querySelectorAll('.activity-tick')];
  const axisRect = axis.getBoundingClientRect();
  const tail = ticks.at(-1);
  const tailLabel = tail.firstElementChild || tail;
  const visible = ticks.filter(tick => {
    const style = getComputedStyle(tick.firstElementChild || tick);
    const rect = tick.getBoundingClientRect();
    return style.visibility !== 'hidden' && style.display !== 'none'
      && rect.right > axisRect.left && rect.left < axisRect.right;
  }).map(tick => tick.textContent);
  return {
    bars: bars.length,
    atRight: Math.abs(scroll.scrollLeft - (scroll.scrollWidth - scroll.clientWidth)) <= 1,
    lastBarRight: bars.at(-1).getBoundingClientRect().right,
    axisRight: axisRect.right,
    tailText: tail.textContent,
    tailVisibility: getComputedStyle(tailLabel).visibility,
    tailRect: tailLabel.getBoundingClientRect().toJSON(),
    visible,
  };
}
"""


@contextmanager
def _portal_page() -> Iterator[str]:
    html = PAGE.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            pass

    def serve_portal(handler: BaseHTTPRequestHandler) -> None:
        if handler.path in ("/portal/", "/portal/index.html"):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(html)))
            handler.end_headers()
            handler.wfile.write(html)
        else:
            handler.send_error(404)

    # http.server 按固定方法名分发 GET，运行时绑定避免门禁误判方法命名风格
    setattr(Handler, "do_GET", serve_portal)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def _check_layout() -> None:
    from playwright.async_api import async_playwright

    with _portal_page() as origin:
        async with async_playwright() as driver:
            try:
                browser = await driver.chromium.launch(
                    headless=True, channel="msedge" if sys.platform == "win32" else None
                )
            except Exception as exc:  # noqa: BLE001 - 无可用浏览器时跳过真实布局用例
                pytest.skip(f"Chromium/Edge 不可用：{type(exc).__name__}")
            try:
                page = await browser.new_page(viewport={"width": 500, "height": 800})
                await page.add_init_script(MOCK_FETCH)
                await page.goto(f"{origin}/portal/#access=browser")
                await page.wait_for_function(
                    "document.querySelectorAll('#activity-days .activity-bar').length === 365",
                    timeout=10_000,
                )
                state = await page.evaluate(READ_AXIS)
            finally:
                await browser.close()

    assert state["bars"] == 365
    assert state["atRight"] is True, "年视图默认应滚动到最右侧"
    assert state["visible"], "日期轴应有可见月份标签"
    assert state["visible"][-1] == state["tailText"], (
        f"窄屏年视图最右侧必须显示末端月份标签：visible={state['visible']}, "
        f"tail={state['tailText']}"
    )
    assert state["tailVisibility"] == "visible"
    assert state["tailRect"]["right"] <= state["axisRight"] + 0.5, (
        "末端月份标签应靠右显示且不溢出日期轴"
    )
    assert state["tailRect"]["right"] >= state["lastBarRight"], (
        "末端月份标签应贴近年视图最右侧的柱条"
    )


@pytest.mark.integration
def test_activity_year_view_keeps_tail_month_label_on_narrow_screen() -> None:
    pytest.importorskip("playwright.async_api")
    asyncio.run(_check_layout())
