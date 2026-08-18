"""Playwright オブジェクトの軽量フェイク（複数のテストファイルで共有）。

実際の Playwright オブジェクトは重いため、`.on()` / `.remove_listener()` /
`.contexts` / `.pages` / `.context` など、`monitor.py` が実際に使うインターフェースだけを
持つフェイクで代替する。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable


class FakeEmitter:
    def __init__(self) -> None:
        self.listeners: dict[str, list[Callable]] = {}

    def on(self, event: str, handler: Callable) -> None:
        self.listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable) -> None:
        self.listeners.get(event, []).remove(handler)

    async def emit(self, event: str, *args: object) -> None:
        # monitor.py 側のリスナーは同期/非同期どちらもありうる（Playwright の実イベント
        # エミッターと同様の挙動）。コルーチンを返す場合は await して実行を完了させる。
        for handler in list(self.listeners.get(event, [])):
            result = handler(*args)
            if inspect.isawaitable(result):
                await result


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


class FakeFrame:
    def __init__(self, page: FakePage) -> None:
        self.page = page


class FakeRequest:
    """`_request_context()`（monitor.py）が辿る `request.frame.page.context` だけを
    持つ最小限のフェイク。実際の Playwright `Request` は非常に多くの属性を持つが、
    ここでのテスト目的には不要。"""

    def __init__(self, frame: FakeFrame) -> None:
        self.frame = frame


class FakeCdpClient:
    """`NetworkMonitorMCP._cdp` の代わりに差し込む、CDP 接続を伴わないフェイク。"""

    def __init__(self, browser: FakeBrowser) -> None:
        self._browser = browser
        self.cdp_endpoint = "ws://fake/endpoint"
        self.cdp_port = 9222

    async def connect(self, port: int) -> FakeBrowser:
        self.cdp_port = port
        return self._browser

    async def disconnect(self) -> None:
        pass
