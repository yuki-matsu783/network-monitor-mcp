"""フィルタ判定・イベントリスナー登録・バッファ管理（参考実装の `monitor.ts` 相当）。

参考実装は CDP の `requestId` を自前の `Map` で管理し、`Network.getResponseBody`
のレスポンスを「まだ body の無い直近のリクエスト」に当てはめるヒューリスティックを
使っていたが、本実装は Playwright の `Response.request` により 1:1 で紐付くため、
そのようなマッチングロジックは不要（設計ドキュメント §2, §5.1）。
"""

from __future__ import annotations

import re
import sys
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable

from playwright.async_api import BrowserContext, Request, Response

from network_monitor_mcp.models import FilterConfig, NetworkRequest, ResponseInfo


def should_include_by_url_and_method(
    url: str, method: str, filter_config: FilterConfig
) -> bool:
    """リクエスト段階のフィルタ判定（URL パターン・HTTP メソッド）。

    早期に弾いて無駄なイベント処理を避けるため `request` イベント時に呼び出す。
    """
    if filter_config.url_include_patterns != "all":
        matched = False
        for pattern in filter_config.url_include_patterns:
            try:
                if re.search(pattern, url):
                    matched = True
                    break
            except re.error as exc:
                print(
                    f"[network-monitor] 不正な URL パターンをスキップしました: {pattern!r} ({exc})",
                    file=sys.stderr,
                )
        if not matched:
            return False

    return method in filter_config.methods if filter_config.methods else True


def should_include_by_content_type(
    mime_type: str | None, filter_config: FilterConfig
) -> bool:
    """レスポンス段階のフィルタ判定（Content-Type）。

    Content-Type はレスポンスでしか分からないため `response` イベント時に呼び出す。
    """
    if filter_config.content_types == "all":
        return True

    if not filter_config.content_types:
        return False

    if not mime_type:
        return False

    return any(
        content_type in mime_type for content_type in filter_config.content_types
    )


class NetworkMonitor:
    """`BrowserContext` にリスナーを登録し、フィルタを通過したリクエストをバッファに貯める。

    リスナーコールバックとツールハンドラは同一の asyncio イベントループ上で
    協調動作するため、`await` を挟まずにバッファを操作する限り明示ロックは不要
    （設計ドキュメント §10）。
    """

    def __init__(self) -> None:
        self._buffer: deque[NetworkRequest] = deque(maxlen=30)
        self._filter: FilterConfig = FilterConfig()
        self._pending: dict[Request, NetworkRequest] = {}
        self._context: BrowserContext | None = None
        self._on_request: Callable[[Request], None] | None = None
        self._on_response: Callable[[Response], Awaitable[None]] | None = None
        self._on_request_failed: Callable[[Request], None] | None = None

    @property
    def is_active(self) -> bool:
        return self._context is not None

    @property
    def context(self) -> BrowserContext | None:
        """現在リスナーを登録している `BrowserContext`（未監視なら `None`）。

        呼び出し側が「今から監視したい context と、現在監視中の context が
        同一かどうか」を判定するために公開する（`cdp_port` 切替検出用）。
        """
        return self._context

    @property
    def buffer(self) -> list[NetworkRequest]:
        return list(self._buffer)

    @property
    def filter(self) -> FilterConfig:
        return self._filter

    @property
    def max_buffer_size(self) -> int:
        assert self._buffer.maxlen is not None
        return self._buffer.maxlen

    def start(
        self, context: BrowserContext, filter_config: FilterConfig, max_buffer_size: int
    ) -> None:
        """`context` にリスナーを登録して監視を開始する。

        既にリスナーが登録済みの場合は一旦解除してから登録し直す。
        """
        self.stop()

        self._buffer = deque(maxlen=max_buffer_size)
        self._filter = filter_config
        self._pending = {}
        self._context = context

        def on_request(request: Request) -> None:
            if not should_include_by_url_and_method(
                request.url, request.method, self._filter
            ):
                return

            try:
                # request.post_data は内部で base64 デコード後に UTF-8 decode() するため、
                # gzip 等のバイナリ/圧縮された POST body だと UnicodeDecodeError を送出する。
                # response.text() 失敗時と同様、監視継続のため握りつぶす（§10 に準ずる）。
                post_data = request.post_data
            except Exception:  # noqa: BLE001
                post_data = None

            self._pending[request] = NetworkRequest(
                uuid=str(uuid.uuid4()),
                url=request.url,
                method=request.method,
                headers=dict(request.headers),
                timestamp=time.time(),
                body=post_data,
            )

        async def on_response(response: Response) -> None:
            pending = self._pending.pop(response.request, None)
            if pending is None:
                return

            mime_type = response.headers.get("content-type", "")
            if not should_include_by_content_type(mime_type, self._filter):
                return

            try:
                body = await response.text()
            except Exception:  # noqa: BLE001 - body 取得失敗は監視継続のため握りつぶす（§10）
                body = None

            pending.response = ResponseInfo(
                status=response.status,
                headers=dict(response.headers),
                mime_type=mime_type,
                body=body,
            )
            pending.response_timestamp = time.time()
            self._buffer.append(pending)

        def on_request_failed(request: Request) -> None:
            # DNS エラー・CORS ブロック・中断などで `response` イベントが来ないリクエスト。
            # 何もしないと `_pending` に残り続け、長時間監視でメモリリークになる。
            self._pending.pop(request, None)

        self._on_request = on_request
        self._on_response = on_response
        self._on_request_failed = on_request_failed
        context.on("request", on_request)
        context.on("response", on_response)
        context.on("requestfailed", on_request_failed)

    def update_filter(self, filter_config: FilterConfig) -> None:
        """フィルタ設定を差し替え、バッファをクリアする（再接続・リスナー再登録は不要）。"""
        self._filter = filter_config
        self._buffer.clear()
        self._pending.clear()

    def stop(self) -> None:
        """登録済みリスナーを解除する。`context` 自体は一切閉じない（§5.4）。"""
        if self._context is not None:
            if self._on_request is not None:
                self._context.remove_listener("request", self._on_request)
            if self._on_response is not None:
                self._context.remove_listener("response", self._on_response)
            if self._on_request_failed is not None:
                self._context.remove_listener("requestfailed", self._on_request_failed)

        self._context = None
        self._on_request = None
        self._on_response = None
        self._on_request_failed = None
        self._pending.clear()
