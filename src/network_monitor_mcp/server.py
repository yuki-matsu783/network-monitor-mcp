"""`NetworkMonitorMCP` クラス。5 ツールの実装本体（参考実装の `index.ts` 相当）。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import UUID4, Field

from network_monitor_mcp.cdp import CdpClient, CdpConnectionError
from network_monitor_mcp.config import load_default_start_monitor_options
from network_monitor_mcp.models import (
    CompactNetworkRequest,
    FilterConfig,
    MonitorStatus,
    NetworkRequest,
    StartMonitorOptions,
)
from network_monitor_mcp.monitor import NetworkMonitor

# get_request_detail の body 切り詰めサイズ（設計ドキュメント §8.5）
MAX_DETAIL_BODY_SIZE = 50 * 1024
# get_recent_requests の body プレビューサイズ（設計ドキュメント §8.4）
BODY_PREVIEW_SIZE = 512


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
                "body previews."
            ),
        )(self.get_recent_requests)

        self.server.tool(
            name="get_request_detail",
            description=(
                "Get full details for a specific request by UUID. Body is limited to 50KB and "
                "headers are omitted by default to prevent MCP context overflow."
            ),
        )(self.get_request_detail)

    async def start_monitor(
        self,
        max_buffer_size: Annotated[int, Field(ge=1, le=50)] | None = None,
        cdp_port: int | None = None,
        filter: FilterConfig | None = None,
    ) -> dict[str, Any]:
        """既存 Chrome の CDP に接続し、ネットワーク監視を開始する。

        既に同じ Chrome (context) を監視中の場合は多重登録せず現在の状態を再利用する。
        `cdp_port` を切り替えて呼び出された場合は、新しい接続先の `context` に対して
        監視を張り直す（§8.1）。
        """
        resolved_max_buffer_size = (
            max_buffer_size
            if max_buffer_size is not None
            else self._defaults.max_buffer_size
        )
        resolved_cdp_port = (
            cdp_port if cdp_port is not None else self._defaults.cdp_port
        )
        resolved_filter = filter if filter is not None else self._defaults.filter

        try:
            browser = await self._cdp.connect(resolved_cdp_port)
        except CdpConnectionError as exc:
            raise ToolError(str(exc)) from exc

        if not browser.contexts:
            raise ToolError(
                "接続先の Chrome にタブが 1 つもありません。"
                "Chrome でタブを 1 つ以上開いてから再実行してください。"
            )

        target_context = browser.contexts[0]
        if not self._monitor.is_active or self._monitor.context is not target_context:
            self._monitor.start(
                target_context, resolved_filter, resolved_max_buffer_size
            )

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
        self, count: int = 10, include_headers: bool = False
    ) -> dict[str, Any]:
        """直近のリクエストを timestamp 降順で最大 `count` 件、簡易表示形式で返す（§8.4）。"""
        # 注: include_headers は参考実装 (playwright-min-network-mcp) の入出力仕様を
        # そのまま踏襲した引数だが、CompactNetworkRequest にヘッダ情報は含まれないため
        # 現状は効果を持たない（参考実装の TS 版でも同様に未使用）。
        del include_headers

        buffer = self._monitor.buffer
        ordered = sorted(buffer, key=lambda r: r.timestamp, reverse=True)[:count]
        requests = [_to_compact(r).model_dump(exclude_none=True) for r in ordered]

        return {
            "total_captured": len(buffer),
            "showing": len(requests),
            "requests": requests,
        }

    async def get_request_detail(
        self, uuid: UUID4, include_headers: bool = False
    ) -> dict[str, Any]:
        """UUID を指定して 1 件の詳細を返す。body は 50KB を超える場合切り詰める（§8.5）。"""
        target_uuid = str(uuid)
        match = next((r for r in self._monitor.buffer if r.uuid == target_uuid), None)

        if match is None:
            raise ToolError(
                f"Request not found: no request with uuid={target_uuid!r} in the "
                "current buffer"
            )

        detail = match.model_copy(deep=True)

        if not include_headers:
            detail.headers = None
            if detail.response is not None:
                detail.response.headers = None

        detail.body = _truncate_body(detail.body)
        if detail.response is not None:
            detail.response.body = _truncate_body(detail.response.body)

        return detail.model_dump()

    def _status(self, status: Literal["started", "updated"]) -> dict[str, Any]:
        return MonitorStatus(
            status=status,
            buffer_size=self._monitor.max_buffer_size,
            filter=self._monitor.filter,
            cdp_endpoint=self._cdp.cdp_endpoint,
            cdp_port=self._cdp.cdp_port,
            total_captured=len(self._monitor.buffer),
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

    if request.body:
        compact.request_body_preview = request.body[:BODY_PREVIEW_SIZE]
        compact.request_body_size = len(request.body)

    return compact


def _truncate_body(body: str | None) -> str | None:
    if body is None or len(body) <= MAX_DETAIL_BODY_SIZE:
        return body

    original_size = len(body)
    return body[:MAX_DETAIL_BODY_SIZE] + f"\n... [truncated from {original_size} bytes]"
