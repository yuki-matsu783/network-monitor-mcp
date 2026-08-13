"""pydantic データモデル定義。

参考実装 (`playwright-min-network-mcp`) の `src/types.ts` を pydantic に置き換えたもの。
フィールド名は Python の慣習に合わせて snake_case に統一している。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class FilterConfig(BaseModel):
    """ネットワーク監視のフィルタ設定。

    - `content_types`: レスポンス段階で判定する Content-Type の許可リスト。
      `"all"` なら無条件で通過、`[]` なら常に除外。
    - `url_include_patterns`: リクエスト段階で判定する URL の正規表現許可リスト。
      `"all"` なら無条件で通過。
    - `methods`: 許可する HTTP メソッド。未指定（None）なら制限なし。
    """

    content_types: list[str] | Literal["all"] = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "text/plain",
    ]
    url_include_patterns: list[str] | Literal["all"] = "all"
    methods: list[str] | None = None


class StartMonitorOptions(BaseModel):
    """`start_monitor` ツールの引数、および settings.json のスキーマ。

    settings.json は本モデルの部分的な JSON として読み込まれ、未指定のフィールドは
    ここに書かれた組み込みデフォルトにフォールバックする（§7.1）。
    """

    max_buffer_size: int = Field(default=30, ge=1, le=50)
    cdp_port: int = 9222
    filter: FilterConfig = Field(default_factory=FilterConfig)


class ResponseInfo(BaseModel):
    """レスポンス側の情報。"""

    status: int
    headers: dict[str, str] | None = None
    mime_type: str
    body: str | None = None


class NetworkRequest(BaseModel):
    """バッファに保持する 1 件分のリクエスト/レスポンス情報（内部表現）。"""

    uuid: str
    url: str
    method: str
    headers: dict[str, str] | None = None
    timestamp: float
    body: str | None = None
    response: ResponseInfo | None = None
    response_timestamp: float | None = None


class CompactNetworkRequest(BaseModel):
    """`get_recent_requests` が返す簡易表示用（512B プレビュー付き）。"""

    uuid: str
    method: str
    url: str
    timestamp: float
    status: int | None = None
    mime_type: str | None = None
    response_timestamp: float | None = None
    request_body_preview: str | None = None
    request_body_size: int | None = None
    response_body_preview: str | None = None
    response_body_size: int | None = None


class MonitorStatus(BaseModel):
    """`start_monitor` / `update_filter` の戻り値。"""

    status: Literal["started", "updated"]
    buffer_size: int
    filter: FilterConfig
    cdp_endpoint: str | None = None
    cdp_port: int
    total_captured: int | None = None
