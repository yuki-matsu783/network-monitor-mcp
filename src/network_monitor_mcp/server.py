"""`NetworkMonitorMCP` クラス。5 ツールの実装本体（参考実装の `index.ts` 相当）。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import UUID4, Field

from network_monitor_mcp.cdp import CdpClient, CdpConnectionError
from network_monitor_mcp.config import load_default_start_monitor_options
from network_monitor_mcp.har import build_har
from network_monitor_mcp.models import (
    CompactNetworkRequest,
    FilterConfig,
    MonitorStatus,
    NetworkRequest,
    RedactionConfig,
    StartMonitorOptions,
    request_duration_ms,
)
from network_monitor_mcp.monitor import NetworkMonitor
from network_monitor_mcp.redaction import apply_redaction, apply_websocket_redaction

# get_request_detail の body 切り詰めサイズ（設計ドキュメント §8.5）
MAX_DETAIL_BODY_SIZE = 50 * 1024
# get_recent_requests の body プレビューサイズ（設計ドキュメント §8.4）
BODY_PREVIEW_SIZE = 512
# get_summary の slowest / recent_failures の最大件数（設計ドキュメント §16.6）
SUMMARY_TOP_N = 5
# search_requests のスニペットの前後文字数（設計ドキュメント §16.7）
SEARCH_SNIPPET_CONTEXT = 100
SEARCHABLE_FIELDS: tuple[Literal["url", "request_body", "response_body"], ...] = (
    "url",
    "request_body",
    "response_body",
)


class NetworkMonitorMCP:
    """network-monitor MCP サーバー本体。

    本ツールはブラウザの起動・終了に一切関与しない（設計ドキュメント §1, §5.4）。
    画面操作（クリック・入力・遷移など）は責務外であり、既存の CDP 対応 Chrome を
    横から観測するだけである。
    """

    def __init__(self, default_options: StartMonitorOptions | None = None) -> None:
        # settings.json による既定値の上書き（設計ドキュメント §7.1）。
        # テスト時は default_options を直接注入できる。
        self._defaults = (
            default_options
            if default_options is not None
            else load_default_start_monitor_options()
        )
        self._cdp = CdpClient()
        self._monitor = NetworkMonitor()
        # セッションレベルのマスク設定（設計ドキュメント §16.10.1）。start_monitor 実行時に
        # 明示的な引数があればそれで上書きされ、無ければ settings.json / 組み込みデフォルトを使う。
        self._redact_config: RedactionConfig = self._defaults.redact

        self.server: MCPServer = MCPServer(name="network-monitor", version="0.1.0")
        self._register_tools()

    def _register_tools(self) -> None:
        self.server.tool(
            name="start_monitor",
            description=(
                "Start network monitoring against an already-running Chrome that exposes "
                "--remote-debugging-port. This tool never launches or closes a browser. "
                'Default: captures API and form data only (JSON, form submissions). Use "all" '
                "content_types to also include static files."
            ),
        )(self.start_monitor)

        self.server.tool(
            name="update_filter",
            description=(
                "Update network monitoring filter settings without reconnecting to Chrome. "
                "Clears the currently captured buffer (does not affect any other MCP's state)."
            ),
        )(self.update_filter)

        self.server.tool(
            name="stop_monitor",
            description=(
                "Stop network monitoring by removing the registered event listeners. "
                "The Chrome browser and its tabs are never closed by this tool."
            ),
        )(self.stop_monitor)

        self.server.tool(
            name="get_recent_requests",
            description=(
                "Get a compact overview of recent network requests with 512B request/response "
                "body previews. Sensitive headers/body fields (e.g. Authorization, password) "
                "are redacted by default; pass redact=false to see raw values for this call."
            ),
        )(self.get_recent_requests)

        self.server.tool(
            name="get_request_detail",
            description=(
                "Get full details for a specific request by UUID. Body is limited to 50KB and "
                "headers are omitted by default to prevent MCP context overflow. Sensitive "
                "headers/body fields are redacted by default; pass redact=false to see raw "
                "values for this call."
            ),
        )(self.get_request_detail)

        self.server.tool(
            name="get_summary",
            description=(
                "Get an aggregate overview of the captured buffer: counts by status class "
                "(2xx/3xx/4xx/5xx/failed), error rate, the slowest requests, and the most "
                "recent failures. Cheaper than paging through get_recent_requests when the "
                "buffer is large. Body previews are redacted by default (redact=false to "
                "disable for this call)."
            ),
        )(self.get_summary)

        self.server.tool(
            name="search_requests",
            description=(
                "Search captured requests by substring (default) or regex (regex=true) over "
                "url/request_body/response_body. Returns matches with a short snippet around "
                "the hit. Matching and snippets are computed on the redacted view by default "
                "(redact=false to search/reveal raw values for this call)."
            ),
        )(self.search_requests)

        self.server.tool(
            name="get_recent_websocket_messages",
            description=(
                "Get recent WebSocket frames (sent and received) captured across all tabs. "
                "Separate from get_recent_requests because WebSocket connections have a "
                "different lifecycle/shape than HTTP requests. Binary frames are reported as "
                "a size placeholder, not decoded. JSON payload fields are redacted by default "
                "(redact=false to see raw values for this call)."
            ),
        )(self.get_recent_websocket_messages)

        self.server.tool(
            name="export_har",
            description=(
                "Export the captured HTTP buffer as a HAR 1.2 file. WebSocket frames are not "
                "included (not representable in HAR 1.2). Pass path to write to disk (large "
                "buffers can produce a large payload if returned inline instead); omit path to "
                "get the HAR JSON back directly. Redacted by default (redact=false to export "
                "raw values for this call)."
            ),
        )(self.export_har)

    async def start_monitor(
        self,
        max_buffer_size: Annotated[int, Field(ge=1, le=50)] | None = None,
        max_ws_buffer_size: Annotated[int, Field(ge=1, le=500)] | None = None,
        cdp_port: int | None = None,
        filter: FilterConfig | None = None,
        redact: RedactionConfig | None = None,
        persist_path: str | None = None,
    ) -> dict[str, Any]:
        """既存 Chrome の CDP に接続し、ネットワーク監視を開始する。

        既に同じ Chrome (browser) を監視中の場合はリスナーを張り直さず、
        `filter`/`max_buffer_size`/`max_ws_buffer_size`/`persist_path`/`redact` の
        変更だけを `NetworkMonitor.configure()` で同期する（敵対的レビュー対応: 以前は
        このケースで一切の設定変更が黙って無視されていた）。`cdp_port` を切り替えて
        呼び出された場合は、新しい接続先に対して監視を張り直す（§8.1）。接続時点で
        開いている全 `BrowserContext`（別ウィンドウ含む）に加え、以後増える新規
        `BrowserContext` にも自動的に追従する（§16.5）。

        `redact` はセッションレベルのマスク設定（§16.10.1）。省略時は settings.json /
        組み込みデフォルトの `RedactionConfig`（既定でマスク有効）を使う。

        `persist_path` を指定すると、バッファに追加されるレコードを JSON Lines として
        指定パスに追記する（§16.11）。書き込み時のマスク要否は `redact`（本呼び出しで
        確定するセッションレベルの設定）の `enabled` のみで判定され、参照系ツールの
        呼び出しレベル引数の影響は受けない。
        """
        resolved_max_buffer_size = (
            max_buffer_size
            if max_buffer_size is not None
            else self._defaults.max_buffer_size
        )
        resolved_max_ws_buffer_size = (
            max_ws_buffer_size
            if max_ws_buffer_size is not None
            else self._defaults.max_ws_buffer_size
        )
        resolved_cdp_port = (
            cdp_port if cdp_port is not None else self._defaults.cdp_port
        )
        resolved_filter = filter if filter is not None else self._defaults.filter
        resolved_redact = redact if redact is not None else self._defaults.redact
        resolved_persist_path = (
            persist_path if persist_path is not None else self._defaults.persist_path
        )

        try:
            browser = await self._cdp.connect(resolved_cdp_port)
        except CdpConnectionError as exc:
            raise ToolError(str(exc)) from exc

        if not browser.contexts:
            raise ToolError(
                "接続先の Chrome にタブが 1 つもありません。"
                "Chrome でタブを 1 つ以上開いてから再実行してください。"
            )

        try:
            if not self._monitor.is_active or self._monitor.browser is not browser:
                self._monitor.start(
                    browser,
                    resolved_filter,
                    resolved_max_buffer_size,
                    resolved_max_ws_buffer_size,
                    persist_path=resolved_persist_path,
                    redact_config=resolved_redact,
                )
            else:
                self._monitor.configure(
                    resolved_filter,
                    resolved_max_buffer_size,
                    resolved_max_ws_buffer_size,
                    resolved_persist_path,
                    resolved_redact,
                )
        except OSError as exc:
            raise ToolError(
                f"永続化ファイルを開けませんでした: {resolved_persist_path!r} ({exc})"
            ) from exc

        # self._redact_config は監視の開始/設定同期が成功した後にのみ更新する
        # （敵対的レビュー対応: 以前は CDP 接続を試みる前に更新していたため、接続失敗や
        # 永続化ファイルのオープン失敗時にも副作用だけが残ってしまっていた）。
        self._redact_config = resolved_redact

        return self._status("started")

    async def update_filter(self, filter: FilterConfig) -> dict[str, Any]:
        """フィルタ設定を差し替え、バッファをクリアする（§8.2）。再接続は行わない。"""
        if not self._monitor.is_active:
            raise ToolError("Network monitoring is not active. Use start_monitor first.")

        self._monitor.update_filter(filter)
        return self._status("updated")

    async def stop_monitor(self) -> dict[str, Any]:
        """イベントリスナーの解除のみ行う。ブラウザ・タブは一切閉じない（§5.4, §8.3）。"""
        self._monitor.stop()
        await self._cdp.disconnect()
        return {
            "status": "stopped",
            "message": "Network monitoring stopped. The browser was not closed.",
        }

    async def get_recent_requests(
        self, count: int = 10, include_headers: bool = False, redact: bool = True
    ) -> dict[str, Any]:
        """直近のリクエストを timestamp 降順で最大 `count` 件、簡易表示形式で返す（§8.4）。

        `redact` は呼び出しレベルのマスク制御（§16.10.1）。実際にマスクするかどうかは
        `self._redact_config.enabled`（セッションレベル）との AND 合成で決まる。
        """
        # 注: include_headers は参考実装 (playwright-min-network-mcp) の入出力仕様を
        # そのまま踏襲した引数だが、CompactNetworkRequest にヘッダ情報は含まれないため
        # 現状は効果を持たない（参考実装の TS 版でも同様に未使用）。
        del include_headers

        effective_redact = self._effective_redact(redact)
        buffer = self._monitor.buffer
        ordered = sorted(buffer, key=lambda r: r.timestamp, reverse=True)[:count]
        requests = [self._to_compact_dict(r, effective_redact) for r in ordered]

        return {
            "total_captured": len(buffer),
            "showing": len(requests),
            "requests": requests,
        }

    async def get_request_detail(
        self, uuid: UUID4, include_headers: bool = False, redact: bool = True
    ) -> dict[str, Any]:
        """UUID を指定して 1 件の詳細を返す。body は 50KB を超える場合切り詰める（§8.5）。

        `redact` は呼び出しレベルのマスク制御（§16.10.1）。実際にマスクするかどうかは
        `self._redact_config.enabled`（セッションレベル）との AND 合成で決まる。
        """
        target_uuid = str(uuid)
        match = next((r for r in self._monitor.buffer if r.uuid == target_uuid), None)

        if match is None:
            raise ToolError(
                f"Request not found: no request with uuid={target_uuid!r} in the "
                "current buffer"
            )

        detail = apply_redaction(match, self._effective_redact(redact), self._redact_config)

        if not include_headers:
            detail.headers = None
            if detail.response is not None:
                detail.response.headers = None

        detail.body = _truncate_body(detail.body)
        if detail.response is not None:
            detail.response.body = _truncate_body(detail.response.body)

        return detail.model_dump()

    async def get_recent_websocket_messages(
        self,
        count: int = 10,
        connection_url_pattern: str | None = None,
        redact: bool = True,
    ) -> dict[str, Any]:
        """直近の WebSocket フレームを timestamp 降順で最大 `count` 件返す（§16.3）。"""
        effective_redact = self._effective_redact(redact)
        buffer = self._monitor.ws_buffer
        total_captured = len(buffer)

        if connection_url_pattern is not None:
            try:
                pattern = re.compile(connection_url_pattern)
            except re.error as exc:
                raise ToolError(
                    f"Invalid regex pattern: {connection_url_pattern!r} ({exc})"
                ) from exc
            buffer = [f for f in buffer if pattern.search(f.connection_url)]

        ordered = sorted(buffer, key=lambda f: f.timestamp, reverse=True)[:count]
        masked = [
            apply_websocket_redaction(f, effective_redact, self._redact_config)
            for f in ordered
        ]

        return {
            "total_captured": total_captured,
            "showing": len(masked),
            "messages": [f.model_dump() for f in masked],
        }

    async def get_summary(self, redact: bool = True) -> dict[str, Any]:
        """バッファの集計サマリを返す（§16.6）。新規イベント購読は行わず、既存バッファに
        対する読み取り専用の集計のみ。"""
        effective_redact = self._effective_redact(redact)
        buffer = self._monitor.buffer
        total = len(buffer)

        by_status_class = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "failed": 0}
        for request in buffer:
            if request.failure is not None:
                by_status_class["failed"] += 1
            elif request.response is not None:
                bucket = f"{request.response.status // 100}xx"
                if bucket in by_status_class:
                    by_status_class[bucket] += 1
                # 1xx 等バケット対象外のステータスは集計しない（稀なケース）。

        error_count = (
            by_status_class["4xx"] + by_status_class["5xx"] + by_status_class["failed"]
        )
        error_rate = (error_count / total) if total else 0.0

        # duration は一度だけ計算し、(request, duration) のペアで保持する
        # （敵対的レビュー対応: 以前はフィルタと sort key で 2 回計算していた）。
        durations = [(r, request_duration_ms(r)) for r in buffer]
        timed = [(r, d) for r, d in durations if d is not None]
        slowest = [
            r for r, _ in sorted(timed, key=lambda pair: pair[1], reverse=True)[:SUMMARY_TOP_N]
        ]
        failures = sorted(
            (r for r in buffer if r.failure is not None),
            key=lambda r: r.timestamp,
            reverse=True,
        )[:SUMMARY_TOP_N]

        time_range = None
        if buffer:
            timestamps = [r.timestamp for r in buffer]
            time_range = {"first": min(timestamps), "last": max(timestamps)}

        return {
            "total_captured": total,
            "by_status_class": by_status_class,
            "error_rate": error_rate,
            "slowest": [self._to_compact_dict(r, effective_redact) for r in slowest],
            "recent_failures": [
                self._to_compact_dict(r, effective_redact) for r in failures
            ],
            "time_range": time_range,
        }

    async def search_requests(
        self,
        query: str,
        fields: list[Literal["url", "request_body", "response_body"]] | None = None,
        regex: bool = False,
        count: int = 10,
        redact: bool = True,
    ) -> dict[str, Any]:
        """本文/URL の全文検索を行う（§16.7）。マッチングとスニペットは `redact` の実効値
        （§16.10.1）に従ったマスク後のテキストに対して行う。"""
        resolved_fields = fields if fields is not None else list(SEARCHABLE_FIELDS)
        effective_redact = self._effective_redact(redact)

        try:
            pattern = (
                re.compile(query) if regex else re.compile(re.escape(query), re.IGNORECASE)
            )
        except re.error as exc:
            raise ToolError(f"Invalid regex pattern: {query!r} ({exc})") from exc

        buffer = sorted(self._monitor.buffer, key=lambda r: r.timestamp, reverse=True)
        results: list[dict[str, Any]] = []

        for request in buffer:
            if len(results) >= count:
                break

            redacted = apply_redaction(request, effective_redact, self._redact_config)
            field_texts: dict[str, str] = {
                "url": redacted.url,
                "request_body": redacted.body or "",
                "response_body": (
                    redacted.response.body if redacted.response is not None else None
                )
                or "",
            }

            for field in resolved_fields:
                text = field_texts.get(field, "")
                if not text:
                    continue
                match = pattern.search(text)
                if match is None:
                    continue

                compact = _compact_dump(redacted)
                compact["matched_field"] = field
                compact["snippet"] = _snippet(text, match)
                results.append(compact)
                break

        return {
            "total_captured": len(buffer),
            "matched": len(results),
            "requests": results,
        }

    async def export_har(self, path: str | None = None, redact: bool = True) -> dict[str, Any]:
        """バッファを HAR 1.2 形式でエクスポートする（§16.9）。WebSocket フレームは
        HAR 1.2 の標準スキーマで表現できないため含まれない（§16.13）。

        エントリは request の `timestamp` 昇順（古い順）で並べる（敵対的レビュー対応:
        以前はバッファの内部順＝response到達順のままだったため、開始が早いが完了が
        遅いリクエストが `entries[]` の後方に来てしまい `startedDateTime` の昇順を
        崩すことがあった）。
        """
        effective_redact = self._effective_redact(redact)
        buffer = sorted(self._monitor.buffer, key=lambda r: r.timestamp)
        masked = [apply_redaction(r, effective_redact, self._redact_config) for r in buffer]
        har = build_har(masked)

        if path is None:
            return {"format": "har", "entry_count": len(masked), "path": None, "har": har}

        try:
            await asyncio.to_thread(_write_har_file, path, har)
        except OSError as exc:
            raise ToolError(f"HAR ファイルを書き込めませんでした: {path!r} ({exc})") from exc

        return {"format": "har", "entry_count": len(masked), "path": path, "har": None}

    def _effective_redact(self, redact: bool) -> bool:
        """呼び出しレベルの `redact` とセッションレベルの `self._redact_config.enabled` を
        AND 合成する（§16.10.1）。どちらか一方でも False ならマスクしない。"""
        return self._redact_config.enabled and redact

    def _to_compact_dict(self, request: NetworkRequest, effective_redact: bool) -> dict[str, Any]:
        """マスクしてから `CompactNetworkRequest` の `dict` に変換する共通ヘルパー。"""
        redacted = apply_redaction(request, effective_redact, self._redact_config)
        return _compact_dump(redacted)

    def _status(self, status: Literal["started", "updated"]) -> dict[str, Any]:
        return MonitorStatus(
            status=status,
            buffer_size=self._monitor.max_buffer_size,
            filter=self._monitor.filter,
            cdp_endpoint=self._cdp.cdp_endpoint,
            cdp_port=self._cdp.cdp_port,
            total_captured=len(self._monitor.buffer),
            redact_enabled=self._redact_config.enabled,
            persist_path=self._monitor.persist_path,
        ).model_dump()

    def run(self) -> None:
        """stdio トランスポートでサーバーを起動する（ブロッキング）。"""
        self.server.run("stdio")


def _to_compact(request: NetworkRequest) -> CompactNetworkRequest:
    compact = CompactNetworkRequest(
        uuid=request.uuid,
        method=request.method,
        url=request.url,
        timestamp=request.timestamp,
    )

    if request.response is not None:
        compact.status = request.response.status
        compact.mime_type = request.response.mime_type
        compact.response_timestamp = request.response_timestamp

        if request.response.body:
            compact.response_body_preview = request.response.body[:BODY_PREVIEW_SIZE]
            compact.response_body_size = len(request.response.body)

    if request.failure is not None:
        compact.failure_text = request.failure.error_text

    if request.body:
        compact.request_body_preview = request.body[:BODY_PREVIEW_SIZE]
        compact.request_body_size = len(request.body)

    return compact


def _compact_dump(request: NetworkRequest) -> dict[str, Any]:
    """`_to_compact()` + `model_dump(exclude_none=True)` の共通ヘルパー
    （get_recent_requests/search_requests/get_summary で共通して使う）。"""
    return _to_compact(request).model_dump(exclude_none=True)


def _write_har_file(path: str, har: dict[str, Any]) -> None:
    """`asyncio.to_thread()` から呼び出す同期ファイル書き込み（§16.9）。"""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(har, f, ensure_ascii=False, indent=2)


def _truncate_body(body: str | None) -> str | None:
    if body is None or len(body) <= MAX_DETAIL_BODY_SIZE:
        return body

    original_size = len(body)
    return body[:MAX_DETAIL_BODY_SIZE] + f"\n... [truncated from {original_size} bytes]"


def _snippet(text: str, match: re.Match[str], context: int = SEARCH_SNIPPET_CONTEXT) -> str:
    """`search_requests` のヒット箇所前後を切り出す（§16.7）。"""
    start = max(0, match.start() - context)
    end = min(len(text), match.end() + context)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"
