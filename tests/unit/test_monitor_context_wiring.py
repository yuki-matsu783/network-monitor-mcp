"""`NetworkMonitor` の複数コンテキスト追従・WebSocket 配線ロジックのユニットテスト
（設計ドキュメント §16.3, §16.5）。フェイクは `tests/unit/_playwright_fakes.py` を使う。
"""

from __future__ import annotations

from network_monitor_mcp.models import FilterConfig
from network_monitor_mcp.monitor import NetworkMonitor
from tests.unit._playwright_fakes import (
    FakeBrowser,
    FakeContext,
    FakeFrame,
    FakePage,
    FakeRequest,
    FakeWebSocket,
)


def test_start_attaches_to_all_existing_contexts() -> None:
    ctx1, ctx2 = FakeContext(), FakeContext()
    browser = FakeBrowser(contexts=[ctx1, ctx2])
    monitor = NetworkMonitor()

    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    assert set(monitor.contexts) == {ctx1, ctx2}
    assert ctx1.listeners["request"]
    assert ctx2.listeners["request"]


async def test_new_context_event_is_followed_automatically() -> None:
    browser = FakeBrowser(contexts=[])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert monitor.contexts == []

    new_ctx = FakeContext()
    await browser.emit("context", new_ctx)

    assert monitor.contexts == [new_ctx]
    assert new_ctx.listeners["request"]


async def test_context_close_detaches_it() -> None:
    ctx = FakeContext()
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert monitor.contexts == [ctx]

    await ctx.emit("close", ctx)

    assert monitor.contexts == []


async def test_context_close_also_removes_its_pages_websocket_listener() -> None:
    """敵対的レビュー対応の回帰テスト: `_detach_context()` は `stop()` と同様、
    context 配下の page の websocket リスナーも解除しなければならない。"""
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert page.listeners["websocket"]  # 前提: attach 済み

    await ctx.emit("close", ctx)

    assert page.listeners["websocket"] == []
    assert page not in monitor._page_handlers


async def test_context_close_clears_pending_requests_for_that_context() -> None:
    """敵対的レビュー対応の回帰テスト: 応答未到達のまま context が閉じられた
    リクエストは `_pending` から解放されなければならない（メモリリーク防止）。"""
    ctx = FakeContext()
    page = FakePage(ctx)
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    stale_request = FakeRequest(FakeFrame(page))
    monitor._pending[stale_request] = object()

    await ctx.emit("close", ctx)

    assert stale_request not in monitor._pending


async def test_individual_page_close_is_tracked_without_context_closing() -> None:
    """敵対的レビュー対応の回帰テスト: ウィンドウ(context)を閉じずに個々のタブだけを
    閉じても `_page_handlers` から解放されなければならない（無制限な増加を防ぐ）。"""
    ctx = FakeContext()
    page = FakePage(ctx)
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    await ctx.emit("page", page)
    assert page in monitor._page_handlers

    await page.emit("close", page)

    assert page not in monitor._page_handlers
    # context 自体はまだ生きているので監視は継続している
    assert monitor.contexts == [ctx]


async def test_websocket_frames_are_captured_from_existing_page() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    ws = FakeWebSocket("wss://example.com/socket")
    await page.emit("websocket", ws)
    await ws.emit("framesent", "hello")
    await ws.emit("framereceived", "world")

    frames = monitor.ws_buffer
    assert len(frames) == 2
    assert {f.direction for f in frames} == {"sent", "received"}
    assert frames[0].connection_url == "wss://example.com/socket"


async def test_websocket_frames_respect_url_filter() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(
        browser,  # type: ignore[arg-type]
        FilterConfig(websocket_url_patterns=["/chat"]),
        max_buffer_size=30,
    )

    ws = FakeWebSocket("wss://example.com/other")
    await page.emit("websocket", ws)
    await ws.emit("framesent", "hello")

    assert monitor.ws_buffer == []


async def test_update_filter_applies_live_to_already_open_websocket() -> None:
    """敵対的レビュー対応の回帰テスト: `websocket_url_patterns` は接続確立時ではなく
    フレームごとに評価されるため、`update_filter()` が既存の接続にも即時反映される。"""
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(websocket_url_patterns="all"), max_buffer_size=30)  # type: ignore[arg-type]

    ws = FakeWebSocket("wss://example.com/chat")
    await page.emit("websocket", ws)
    await ws.emit("framesent", "before-update")
    assert len(monitor.ws_buffer) == 1

    monitor.update_filter(FilterConfig(websocket_url_patterns=["/does-not-match"]))
    await ws.emit("framesent", "after-update")

    # update_filter() 自体がバッファをクリアするため、フィルタ変更前のフレームも消える。
    # ここで確認したいのは「更新後のフレームが新たに追加されないこと」。
    assert monitor.ws_buffer == []


async def test_new_page_in_existing_context_is_followed() -> None:
    ctx = FakeContext()
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    new_page = FakePage(ctx)
    await ctx.emit("page", new_page)
    ws = FakeWebSocket("wss://example.com/socket")
    await new_page.emit("websocket", ws)
    await ws.emit("framesent", "hi")

    assert len(monitor.ws_buffer) == 1


def test_stop_removes_all_registered_listeners() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    monitor.stop()

    assert browser.listeners["context"] == []
    assert ctx.listeners["request"] == []
    assert ctx.listeners["response"] == []
    assert ctx.listeners["requestfailed"] == []
    assert ctx.listeners["page"] == []
    assert ctx.listeners["close"] == []
    assert page.listeners["websocket"] == []
    assert monitor.is_active is False
    assert monitor.contexts == []


async def test_max_ws_buffer_size_is_respected() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(
        browser, FilterConfig(), max_buffer_size=30, max_ws_buffer_size=2  # type: ignore[arg-type]
    )

    ws = FakeWebSocket("wss://example.com/socket")
    await page.emit("websocket", ws)
    for i in range(5):
        await ws.emit("framesent", f"msg-{i}")

    assert len(monitor.ws_buffer) == 2
    assert monitor.max_ws_buffer_size == 2
