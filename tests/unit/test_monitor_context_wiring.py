"""`NetworkMonitor` の複数コンテキスト追従・WebSocket 配線ロジックのユニットテスト
（設計ドキュメント §16.3, §16.5）。

実際の Playwright オブジェクトは重いため、`.on()` / `.remove_listener()` /
`.contexts` / `.pages` / `.context` など、`monitor.py` が実際に使うインターフェースだけを
持つ軽量フェイクで代替する。
"""

from __future__ import annotations

from collections.abc import Callable

from network_monitor_mcp.models import FilterConfig
from network_monitor_mcp.monitor import NetworkMonitor


class FakeEmitter:
    def __init__(self) -> None:
        self.listeners: dict[str, list[Callable]] = {}

    def on(self, event: str, handler: Callable) -> None:
        self.listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable) -> None:
        self.listeners.get(event, []).remove(handler)

    def emit(self, event: str, *args: object) -> None:
        for handler in list(self.listeners.get(event, [])):
            handler(*args)


class FakeWebSocket(FakeEmitter):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.url = url


class FakePage(FakeEmitter):
    def __init__(self, context: FakeContext) -> None:
        super().__init__()
        self.context = context


class FakeContext(FakeEmitter):
    def __init__(self, pages: list[FakePage] | None = None) -> None:
        super().__init__()
        self.pages: list[FakePage] = pages or []


class FakeBrowser(FakeEmitter):
    def __init__(self, contexts: list[FakeContext] | None = None) -> None:
        super().__init__()
        self.contexts: list[FakeContext] = contexts or []


def test_start_attaches_to_all_existing_contexts() -> None:
    ctx1, ctx2 = FakeContext(), FakeContext()
    browser = FakeBrowser(contexts=[ctx1, ctx2])
    monitor = NetworkMonitor()

    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    assert set(monitor.contexts) == {ctx1, ctx2}
    assert ctx1.listeners["request"]
    assert ctx2.listeners["request"]


def test_new_context_event_is_followed_automatically() -> None:
    browser = FakeBrowser(contexts=[])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert monitor.contexts == []

    new_ctx = FakeContext()
    browser.emit("context", new_ctx)

    assert monitor.contexts == [new_ctx]
    assert new_ctx.listeners["request"]


def test_context_close_detaches_it() -> None:
    ctx = FakeContext()
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert monitor.contexts == [ctx]

    ctx.emit("close", ctx)

    assert monitor.contexts == []


def test_websocket_frames_are_captured_from_existing_page() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    ws = FakeWebSocket("wss://example.com/socket")
    page.emit("websocket", ws)
    ws.emit("framesent", "hello")
    ws.emit("framereceived", "world")

    frames = monitor.ws_buffer
    assert len(frames) == 2
    assert {f.direction for f in frames} == {"sent", "received"}
    assert frames[0].connection_url == "wss://example.com/socket"


def test_websocket_frames_respect_url_filter() -> None:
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
    page.emit("websocket", ws)
    ws.emit("framesent", "hello")

    assert monitor.ws_buffer == []


def test_new_page_in_existing_context_is_followed() -> None:
    ctx = FakeContext()
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    new_page = FakePage(ctx)
    ctx.emit("page", new_page)
    ws = FakeWebSocket("wss://example.com/socket")
    new_page.emit("websocket", ws)
    ws.emit("framesent", "hi")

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


def test_max_ws_buffer_size_is_respected() -> None:
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(
        browser, FilterConfig(), max_buffer_size=30, max_ws_buffer_size=2  # type: ignore[arg-type]
    )

    ws = FakeWebSocket("wss://example.com/socket")
    page.emit("websocket", ws)
    for i in range(5):
        ws.emit("framesent", f"msg-{i}")

    assert len(monitor.ws_buffer) == 2
    assert monitor.max_ws_buffer_size == 2
