"""フィルタ判定・イベントリスナー登録・バッファ管理（参考実装の `monitor.ts` 相当）。

参考実装は CDP の `requestId` を自前の `Map` で管理し、`Network.getResponseBody`
のレスポンスを「まだ body の無い直近のリクエスト」に当てはめるヒューリスティックを
使っていたが、本実装は Playwright の `Response.request` により 1:1 で紐付くため、
そのようなマッチングロジックは不要（設計ドキュメント §2, §5.1）。
"""

from __future__ import annotations

import asyncio
import re
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import IO, Literal

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Request,
    Response,
    WebSocket,
)

from network_monitor_mcp.models import (
    FailureInfo,
    FilterConfig,
    NetworkRequest,
    RedactionConfig,
    ResponseInfo,
    TimingInfo,
    WebSocketFrame,
)
from network_monitor_mcp.redaction import apply_redaction, apply_websocket_redaction

DEFAULT_MAX_WS_BUFFER_SIZE = 100


def _matches_any_pattern(text: str, patterns: list[str], *, warn_label: str) -> bool:
    """`patterns` のいずれかの正規表現が `text` にマッチするかを判定する共通ヘルパー。

    `should_include_by_url_and_method` の URL 判定と `should_include_websocket` の
    接続 URL 判定は同じ「正規表現リストを順に試し、不正なパターンは警告して読み飛ばす」
    形をしていたため、敵対的レビューの指摘（重複ロジックがドリフトする恐れ）を受けて
    共通化した。
    """
    for pattern in patterns:
        try:
            if re.search(pattern, text):
                return True
        except re.error as exc:
            print(
                f"[network-monitor] 不正な{warn_label}パターンをスキップしました: "
                f"{pattern!r} ({exc})",
                file=sys.stderr,
            )
    return False


def should_include_by_url_and_method(
    url: str, method: str, filter_config: FilterConfig
) -> bool:
    """リクエスト段階のフィルタ判定（URL パターン・HTTP メソッド）。

    早期に弾いて無駄なイベント処理を避けるため `request` イベント時に呼び出す。
    """
    if filter_config.url_include_patterns != "all" and not _matches_any_pattern(
        url, filter_config.url_include_patterns, warn_label="URL "
    ):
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


def should_include_by_status(status: int, filter_config: FilterConfig) -> bool:
    """レスポンス段階のフィルタ判定（ステータスコード、設計ドキュメント §16.8）。

    `status_codes` が未指定（None）なら無条件で通過する。
    """
    if filter_config.status_codes is None:
        return True

    return status in filter_config.status_codes


def should_include_websocket(connection_url: str, filter_config: FilterConfig) -> bool:
    """WebSocket 接続のフィルタ判定（設計ドキュメント §16.3）。

    `websocket_url_patterns` が `"all"`（既定）なら無条件で通過する。
    呼び出しごとに評価する（接続確立時だけでなくフレーム単位で呼ぶことで、
    `update_filter()` による変更が既に開いている接続にも即時反映されるようにする）。
    """
    if filter_config.websocket_url_patterns == "all":
        return True

    return _matches_any_pattern(
        connection_url, filter_config.websocket_url_patterns, warn_label="websocket URL "
    )


def _timing_from_playwright(raw: dict[str, float] | None) -> TimingInfo | None:
    """Playwright `Request.timing`（camelCase の dict）を `TimingInfo` に変換する
    （設計ドキュメント §16.4）。取得できないフィールドは Playwright の慣習に合わせ
    `-1` のまま保持する（0 に丸めない）。"""
    if not raw:
        return None

    return TimingInfo(
        start_time=raw.get("startTime", -1),
        domain_lookup_start=raw.get("domainLookupStart", -1),
        domain_lookup_end=raw.get("domainLookupEnd", -1),
        connect_start=raw.get("connectStart", -1),
        connect_end=raw.get("connectEnd", -1),
        secure_connection_start=raw.get("secureConnectionStart", -1),
        request_start=raw.get("requestStart", -1),
        response_start=raw.get("responseStart", -1),
        response_end=raw.get("responseEnd", -1),
    )


def _frame_payload_to_str(payload: bytes | str) -> tuple[str, Literal["text", "binary"]]:
    """WebSocket フレームの payload（Playwright は text は `str`、binary は `bytes` で渡す）
    を `WebSocketFrame.payload`（str固定）用に変換する（設計ドキュメント §16.3）。

    binary フレームは非可逆なデコードで内容を破壊しないよう、プレースホルダ文字列に
    置き換える（サイズだけ分かれば十分というユースケースを想定）。
    """
    if isinstance(payload, str):
        return payload, "text"
    return f"<binary frame: {len(payload)} bytes>", "binary"


def _try_remove_listener(emitter: object, event: str, handler: Callable) -> None:
    """`remove_listener` を試みる。既に閉じた `context`/`page` に対する解除は失敗しうる
    （設計ドキュメント §16.5, §5.4）ため、監視の停止処理自体は継続させるべく警告ログに
    留めて握りつぶす（§10 の「監視継続を優先する」方針に準ずる）。"""
    try:
        emitter.remove_listener(event, handler)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        print(
            f"[network-monitor] リスナー解除に失敗しました（無視して継続します）: "
            f"event={event!r} ({exc})",
            file=sys.stderr,
        )


def _request_context(request: Request) -> BrowserContext | None:
    """`Request` が属する `BrowserContext` を辿る。ページ/フレームが既に破棄されている
    等の理由で辿れない場合は `None`（呼び出し側は「所属不明」として扱う）。"""
    try:
        return request.frame.page.context
    except Exception:  # noqa: BLE001
        return None


class NetworkMonitor:
    """`Browser` 配下の全 `BrowserContext`（既存分・実行中に増える分の両方）に
    リスナーを登録し、フィルタを通過したリクエスト/WebSocket フレームをバッファに貯める。

    リスナーコールバックとツールハンドラは同一の asyncio イベントループ上で
    協調動作するため、`await` を挟まずにバッファを操作する限り明示ロックは不要
    （設計ドキュメント §10）。ただし永続化ファイルへの書き込みは `asyncio.to_thread`
    で別スレッドに逃がしているため、そのファイルオブジェクト自体の open/write/close は
    `_persist_file_lock`（`threading.Lock`）で保護する（敵対的レビューで指摘された
    close() と書き込みスレッドの競合を防ぐため）。

    複数タブ／新規ウィンドウへの追従（設計ドキュメント §16.5）は `Browser.on("context")`
    イベントで実現する（ローカル Chrome の低頻度な状態変化に対してポーリングを行う
    必要はないことを実装時に確認済み。§16.14-1 は解決）。
    WebSocket 監視（§16.3）は `websocket` イベントが `BrowserContext` ではなく `Page`
    に生えている点に注意（Playwright の実 API を実装時に確認して確定。§16.14-2 は解決）。
    """

    def __init__(self) -> None:
        self._buffer: deque[NetworkRequest] = deque(maxlen=30)
        self._ws_buffer: deque[WebSocketFrame] = deque(maxlen=DEFAULT_MAX_WS_BUFFER_SIZE)
        self._filter: FilterConfig = FilterConfig()
        self._pending: dict[Request, NetworkRequest] = {}

        self._browser: Browser | None = None
        self._on_new_context: Callable[[BrowserContext], None] | None = None
        # context ごとに登録したリスナーを覚えておき、stop() / _detach_context() で
        # 個別に remove_listener できるようにする。
        self._context_handlers: dict[BrowserContext, dict[str, Callable]] = {}
        # page ごとに登録した websocket リスナー（新規タブにも同じ処理を張るため）。
        self._page_handlers: dict[Page, Callable[[WebSocket], None]] = {}

        # バッファのファイル永続化（設計ドキュメント §16.11）。persist_path が指定された
        # セッションでのみ使う。書き込み時のマスク要否はセッションレベルの
        # `redact_config.enabled` のみで判定する（呼び出しレベルの redact はここに影響しない）。
        self._persist_path: Path | None = None
        self._persist_file: IO[str] | None = None
        self._redact_config_for_persist: RedactionConfig = RedactionConfig()
        self._persist_file_lock = threading.Lock()

    @property
    def is_active(self) -> bool:
        return self._browser is not None

    @property
    def browser(self) -> Browser | None:
        """現在監視中の `Browser`（未監視なら `None`）。

        呼び出し側が「今から監視したい接続と、現在監視中の接続が同一かどうか」を
        判定するために公開する（`cdp_port` 切替検出用）。
        """
        return self._browser

    @property
    def contexts(self) -> list[BrowserContext]:
        """現在リスナーを登録している `BrowserContext` の一覧（設計ドキュメント §16.5）。"""
        return list(self._context_handlers)

    @property
    def buffer(self) -> list[NetworkRequest]:
        return list(self._buffer)

    @property
    def ws_buffer(self) -> list[WebSocketFrame]:
        return list(self._ws_buffer)

    @property
    def filter(self) -> FilterConfig:
        return self._filter

    @property
    def max_buffer_size(self) -> int:
        assert self._buffer.maxlen is not None
        return self._buffer.maxlen

    @property
    def max_ws_buffer_size(self) -> int:
        assert self._ws_buffer.maxlen is not None
        return self._ws_buffer.maxlen

    @property
    def persist_path(self) -> str | None:
        return str(self._persist_path) if self._persist_path is not None else None

    @property
    def redact_config_for_persist(self) -> RedactionConfig:
        """永続化に使われているセッションレベルのマスク設定（テスト・状態確認用）。"""
        return self._redact_config_for_persist

    def start(
        self,
        browser: Browser,
        filter_config: FilterConfig,
        max_buffer_size: int,
        max_ws_buffer_size: int = DEFAULT_MAX_WS_BUFFER_SIZE,
        persist_path: str | None = None,
        redact_config: RedactionConfig | None = None,
    ) -> None:
        """`browser` 配下の全 `BrowserContext` にリスナーを登録して監視を開始する。

        既にリスナーが登録済みの場合は一旦解除してから登録し直す。今後 `browser` に
        新規 `BrowserContext` が増えた場合も自動的にリスナーを追加登録する（§16.5）。

        `persist_path` を指定すると、バッファに追加されるたびに同じレコードを JSON Lines
        として追記する（§16.11）。ファイルが開けない場合（権限不足等）は `OSError` が
        そのまま送出される（呼び出し側の `server.py` で `ToolError` に変換する）。
        その際 `self._browser` はまだセットしていないため `is_active` は `False` のまま
        残り、呼び出し側が同じ `browser` に対して安全に `start()` を再試行できる
        （敵対的レビュー: 以前は `self._browser` を先にセットしていたため、open失敗後は
        `is_active=True` かつリスナー0件という壊れた状態で固着し、再試行もできなかった）。
        """
        self.stop()

        # 永続化ファイルを開く（失敗しうる処理）は、`self._browser` をセットして
        # `is_active` を真にする前に行う。
        self._reconfigure_persistence(persist_path, redact_config or RedactionConfig())

        self._buffer = deque(maxlen=max_buffer_size)
        self._ws_buffer = deque(maxlen=max_ws_buffer_size)
        self._filter = filter_config
        self._pending = {}
        self._browser = browser

        def on_new_context(context: BrowserContext) -> None:
            self._attach_context(context)

        browser.on("context", on_new_context)
        self._on_new_context = on_new_context

        for context in browser.contexts:
            self._attach_context(context)

    def configure(
        self,
        filter_config: FilterConfig,
        max_buffer_size: int,
        max_ws_buffer_size: int,
        persist_path: str | None,
        redact_config: RedactionConfig,
    ) -> None:
        """既に `start()` 済みの `browser`/リスナーはそのままに、フィルタ・バッファ上限・
        永続化・セッションレベルのマスク設定だけを差し替える。

        敵対的レビューの指摘対応: 以前は `start_monitor()` が「同じ browser を監視中なら
        `NetworkMonitor.start()` を丸ごとスキップする」ガードを持っていたため、その場合
        `filter`/`max_buffer_size`/`max_ws_buffer_size`/`persist_path` の変更が黙って
        無視され（`redact` だけがガード外で `NetworkMonitorMCP._redact_config` に反映され
        `_redact_config_for_persist` と食い違う、という別の指摘にもつながっていた）、
        呼び出し側は反映されたと誤認しうる状態だった。`start_monitor()` は browser 未変更
        時に本メソッドを呼ぶことで、リスナーを張り直さずに全設定を確実に同期する。
        """
        self._reconfigure_persistence(persist_path, redact_config)
        self._filter = filter_config

        if self._buffer.maxlen != max_buffer_size:
            self._buffer = deque(self._buffer, maxlen=max_buffer_size)
        if self._ws_buffer.maxlen != max_ws_buffer_size:
            self._ws_buffer = deque(self._ws_buffer, maxlen=max_ws_buffer_size)

    def _reconfigure_persistence(
        self, persist_path: str | None, redact_config: RedactionConfig
    ) -> None:
        """`persist_path`/`redact_config` を現在の状態に同期する。`start()` と
        `configure()` の共通処理（§16.11 まわりの重複を避けるため切り出した）。

        パスが変わっていなければファイルは開き直さず、マスク設定のみ更新する。
        """
        new_path = Path(persist_path) if persist_path is not None else None

        if new_path == self._persist_path:
            self._redact_config_for_persist = redact_config
            return

        self._close_persist_file()
        self._redact_config_for_persist = redact_config

        if new_path is not None:
            # ここで OSError が送出されうる。呼び出し側（start_monitor）で ToolError に
            # 変換される。この時点では self._persist_path は更新しない
            # （open 失敗時に「永続化中」だと誤認させないため）。
            persist_file = new_path.open("a", encoding="utf-8")
            with self._persist_file_lock:
                self._persist_file = persist_file
            self._persist_path = new_path
        else:
            self._persist_path = None

    def _attach_context(self, context: BrowserContext) -> None:
        if context in self._context_handlers:
            return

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
            if not should_include_by_status(response.status, self._filter):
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

            try:
                # Playwright の仕様上、`responseEnd` は `requestfinished` 到達まで確定しない
                # ことがある（§16.14-3）。その場合は TimingInfo 側で -1（未確定）のまま返る。
                pending.timing = _timing_from_playwright(response.request.timing)
            except Exception:  # noqa: BLE001 - timing 取得失敗も監視継続のため握りつぶす（§10）
                pending.timing = None

            self._buffer.append(pending)
            await self._persist_if_needed(pending)

        async def on_request_failed(request: Request) -> None:
            # DNS エラー・CORS ブロック・中断などで `response` イベントが来ないリクエスト。
            # 何もしないと `_pending` に残り続け、長時間監視でメモリリークになる（§16.2）。
            pending = self._pending.pop(request, None)
            if pending is None:
                return
            if not self._filter.include_failed_requests:
                return

            pending.failure = FailureInfo(
                error_text=request.failure or "unknown error", timestamp=time.time()
            )
            self._buffer.append(pending)
            await self._persist_if_needed(pending)

        def on_new_page(page: Page) -> None:
            self._attach_page(page)

        def on_context_close(closed_context: BrowserContext) -> None:
            self._detach_context(closed_context)

        context.on("request", on_request)
        context.on("response", on_response)
        context.on("requestfailed", on_request_failed)
        context.on("page", on_new_page)
        context.on("close", on_context_close)

        self._context_handlers[context] = {
            "request": on_request,
            "response": on_response,
            "requestfailed": on_request_failed,
            "page": on_new_page,
            "close": on_context_close,
        }

        # 既に開いている page にも WebSocket 監視を張る（`"page"` イベントは今後の
        # 新規タブのみを捕捉するため、既存分は明示的に走査する）。
        for page in context.pages:
            self._attach_page(page)

    def _detach_context(self, context: BrowserContext) -> None:
        """ウィンドウが閉じられた等で `context` が消滅した際、内部の追跡状態を掃除する。

        `context.close()` は本ツールからは絶対に呼ばない（§5.4）。ここではあくまで
        既に閉じられた `context` に対する参照・リスナー登録の後始末のみ行う。
        `stop()` と同じ後始末（page の websocket リスナー解除・`_pending` の解放）を
        this context 分だけ行う（敵対的レビュー: 以前は `_page_handlers` からの削除のみで
        `remove_listener` を呼んでおらず、`stop()` と非対称だった）。
        """
        handlers = self._context_handlers.pop(context, None)
        if handlers is not None:
            for event, handler in handlers.items():
                _try_remove_listener(context, event, handler)

        for page in [p for p in self._page_handlers if p.context is context]:
            handler = self._page_handlers.pop(page, None)
            if handler is not None:
                _try_remove_listener(page, "websocket", handler)

        stale_requests = [r for r in self._pending if _request_context(r) is context]
        for request in stale_requests:
            self._pending.pop(request, None)

    def _attach_page(self, page: Page) -> None:
        if page in self._page_handlers:
            return

        def on_websocket(ws: WebSocket) -> None:
            self._attach_websocket(ws)

        def on_page_close(_closed_page: Page) -> None:
            # 個々のタブが閉じられた場合（親 context は開いたまま）の後始末。
            # ページ自体が閉じているため remove_listener は不要（Playwright 側で
            # 当該 Page への参照は破棄される）。ここでは _page_handlers の無制限な
            # 増加を防ぐことが目的（敵対的レビューで指摘されたリーク対応）。
            self._page_handlers.pop(page, None)

        page.on("websocket", on_websocket)
        page.on("close", on_page_close)
        self._page_handlers[page] = on_websocket

    def _attach_websocket(self, ws: WebSocket) -> None:
        # フィルタ判定はここでは行わない。`update_filter()` による変更を既存接続にも
        # 即時反映させるため、フレーム単位（_record_ws_frame）で毎回評価する
        # （敵対的レビュー: 接続確立時の一度きりの判定だと update_filter が効かなかった）。
        async def on_frame_sent(payload: bytes | str) -> None:
            await self._record_ws_frame(ws, "sent", payload)

        async def on_frame_received(payload: bytes | str) -> None:
            await self._record_ws_frame(ws, "received", payload)

        ws.on("framesent", on_frame_sent)
        ws.on("framereceived", on_frame_received)
        # WebSocket オブジェクト単位の明示的な remove_listener は行わない。close 後は
        # Playwright 側で当該オブジェクトへの参照が失われるため、stop() 時点で
        # 既にクローズ済みの WebSocket まで個別に後始末する実害はないと判断した。

    async def _record_ws_frame(
        self, ws: WebSocket, direction: Literal["sent", "received"], payload: bytes | str
    ) -> None:
        if not should_include_websocket(ws.url, self._filter):
            return

        text, opcode = _frame_payload_to_str(payload)
        frame = WebSocketFrame(
            uuid=str(uuid.uuid4()),
            connection_url=ws.url,
            direction=direction,
            timestamp=time.time(),
            payload=text,
            opcode=opcode,
        )
        self._ws_buffer.append(frame)
        await self._persist_ws_frame_if_needed(frame)

    async def _persist_if_needed(self, request: NetworkRequest) -> None:
        """`persist_path` が指定されているセッションでのみ JSONL に 1 行追記する（§16.11）。

        マスクはセッションレベルの `redact_config.enabled` のみで判定する（呼び出し
        レベルの `redact` 引数はツール応答にしか影響せず、永続化には影響しない）。
        """
        masked = apply_redaction(
            request, self._redact_config_for_persist.enabled, self._redact_config_for_persist
        )
        await self._persist_line(masked.model_dump_json())

    async def _persist_ws_frame_if_needed(self, frame: WebSocketFrame) -> None:
        """WebSocket フレーム版の `_persist_if_needed`（敵対的レビュー: 以前は HTTP のみ
        永続化され WebSocket フレームは JSONL に一切書かれていなかった）。"""
        masked = apply_websocket_redaction(
            frame, self._redact_config_for_persist.enabled, self._redact_config_for_persist
        )
        await self._persist_line(masked.model_dump_json())

    async def _persist_line(self, line: str) -> None:
        if self._persist_file is None:
            return

        try:
            await asyncio.to_thread(self._append_persist_line, line + "\n")
        except Exception as exc:  # noqa: BLE001 - 永続化失敗は監視継続のため握りつぶす（§10）
            print(
                f"[network-monitor] 永続化ファイルへの書き込みに失敗しました（無視して継続します）: {exc}",
                file=sys.stderr,
            )

    def _append_persist_line(self, line: str) -> None:
        """別スレッドから呼ばれる。`_persist_file_lock` で `_close_persist_file()` との
        競合を防ぐ（敵対的レビュー: 以前はロックが無く、`stop()` の close() と
        このメソッドの write()/flush() が同時に走ると `ValueError: I/O operation on
        closed file` が発生しレコードが無警告で欠落しうった）。"""
        with self._persist_file_lock:
            if self._persist_file is None:
                return
            self._persist_file.write(line)
            self._persist_file.flush()

    def _close_persist_file(self) -> None:
        with self._persist_file_lock:
            if self._persist_file is not None:
                try:
                    self._persist_file.close()
                except OSError as exc:
                    print(
                        f"[network-monitor] 永続化ファイルのクローズに失敗しました: {exc}",
                        file=sys.stderr,
                    )
            self._persist_file = None

    def update_filter(self, filter_config: FilterConfig) -> None:
        """フィルタ設定を差し替え、バッファをクリアする（再接続・リスナー再登録は不要）。"""
        self._filter = filter_config
        self._buffer.clear()
        self._ws_buffer.clear()
        self._pending.clear()

    def stop(self) -> None:
        """登録済みリスナーを解除する。`browser`/`context`/`page` 自体は一切閉じない（§5.4）。"""
        if self._browser is not None and self._on_new_context is not None:
            self._browser.remove_listener("context", self._on_new_context)

        for context, handlers in self._context_handlers.items():
            for event, handler in handlers.items():
                _try_remove_listener(context, event, handler)

        for page, handler in self._page_handlers.items():
            _try_remove_listener(page, "websocket", handler)

        self._context_handlers.clear()
        self._page_handlers.clear()
        self._browser = None
        self._on_new_context = None
        self._pending.clear()

        self._close_persist_file()
        self._persist_path = None
        self._redact_config_for_persist = RedactionConfig()
