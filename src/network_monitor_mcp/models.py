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
    - `status_codes`: レスポンス段階で判定するステータスコードの許可リスト
      （設計ドキュメント §16.8）。未指定（None）なら制限なし。
    - `include_failed_requests`: CORS ブロックや DNS 失敗など `response` に到達しなかった
      リクエストもバッファに含めるか（設計ドキュメント §16.2）。
    - `websocket_url_patterns`: WebSocket 接続 URL の正規表現許可リスト（設計ドキュメント
      §16.3）。`"all"`（既定）なら無条件で通過。
    """

    content_types: list[str] | Literal["all"] = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "text/plain",
    ]
    url_include_patterns: list[str] | Literal["all"] = "all"
    methods: list[str] | None = None
    status_codes: list[int] | None = None
    include_failed_requests: bool = True
    websocket_url_patterns: list[str] | Literal["all"] = "all"


class RedactionConfig(BaseModel):
    """機密情報マスキングの設定（設計ドキュメント §16.10）。

    `enabled` はセッションレベル（`start_monitor` 呼び出し時に確定する、監視セッション
    全体に対する既定値）のオン/オフを表す。実際にレスポンスをマスクするかどうかは、
    各参照系ツールの呼び出しレベル引数 `redact` との AND 合成（`session.enabled and
    call.redact`）で決まる（§16.10.1）。どちらか一方でも「無効」であればマスクしない。
    """

    enabled: bool = True
    header_names: list[str] = [
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-api-key",
    ]
    body_field_names: list[str] = [
        "password",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "api_key",
        "authorization",
        "client_secret",
    ]
    mask: str = "***REDACTED***"


class StartMonitorOptions(BaseModel):
    """`start_monitor` ツールの引数、および settings.json のスキーマ。

    settings.json は本モデルの部分的な JSON として読み込まれ、未指定のフィールドは
    ここに書かれた組み込みデフォルトにフォールバックする（§7.1）。
    """

    max_buffer_size: int = Field(default=30, ge=1, le=50)
    # WebSocket フレーム用バッファの上限（設計ドキュメント §16.3）。HTTP 用の
    # max_buffer_size とは独立したリングバッファを持つため、既定値も別に設ける。
    max_ws_buffer_size: int = Field(default=100, ge=1, le=500)
    cdp_port: int = 9222
    filter: FilterConfig = Field(default_factory=FilterConfig)
    redact: RedactionConfig = Field(default_factory=RedactionConfig)
    # バッファのファイル永続化（設計ドキュメント §16.11）。未指定（None）なら永続化しない。
    # 書き込み時のマスク要否は `redact.enabled`（セッションレベル）のみで判定する。
    persist_path: str | None = None


class ResponseInfo(BaseModel):
    """レスポンス側の情報。"""

    status: int
    headers: dict[str, str] | None = None
    mime_type: str
    body: str | None = None


class TimingInfo(BaseModel):
    """Playwright `Request.timing`（CDP ResourceTiming 相当）をそのまま写した、各フェーズの
    所要時間（ミリ秒、リクエスト開始からの相対値）。取得できない値は -1 のまま保持する
    （Playwright の仕様に合わせ、0 に丸めない）（設計ドキュメント §16.4）。
    """

    start_time: float
    domain_lookup_start: float
    domain_lookup_end: float
    connect_start: float
    connect_end: float
    secure_connection_start: float
    request_start: float
    response_start: float
    response_end: float


class FailureInfo(BaseModel):
    """`requestfailed` イベントで得られる失敗理由（設計ドキュメント §16.2）。"""

    error_text: str
    timestamp: float


class WebSocketFrame(BaseModel):
    """WebSocket の 1 フレーム（送受信）（設計ドキュメント §16.3）。

    HTTP の `NetworkRequest` とはライフサイクル・データ形状が異なるため、専用バッファ・
    専用ツール（`get_recent_websocket_messages`）を持つ独立したモデルとして扱う。
    """

    uuid: str
    connection_url: str  # WebSocket 接続先 URL（ws:// / wss://）
    direction: Literal["sent", "received"]
    timestamp: float
    payload: str
    opcode: Literal["text", "binary"]


class NetworkRequest(BaseModel):
    """バッファに保持する 1 件分のリクエスト/レスポンス情報（内部表現）。

    `response` と `failure` は排他: 通信が成功して `response` イベントに到達したものは
    `failure=None`、`requestfailed` に到達したものは `response=None` になる。
    """

    uuid: str
    url: str
    method: str
    headers: dict[str, str] | None = None
    timestamp: float
    body: str | None = None
    response: ResponseInfo | None = None
    response_timestamp: float | None = None
    timing: TimingInfo | None = None
    failure: FailureInfo | None = None


def request_duration_ms(request: NetworkRequest) -> float | None:
    """リクエストの所要時間（ミリ秒）を算出する。

    `timing`（`response_end`/`start_time` とも確定している場合）を優先し、
    確定していない場合（§16.14-3）は `response_timestamp - timestamp`（秒→ミリ秒換算）
    にフォールバックする。どちらも無ければ `None`（未完了・算出不能）を返す。

    `export_har`（har.py の `time` フィールド）と `get_summary`（§16.6 の「遅いリクエスト」
    判定）の両方で使う共通ロジック。敵対的レビューで指摘された、この 2 箇所が別々に
    「所要時間」を再実装して乖離していた重複を解消するために切り出した。
    """
    timing = request.timing
    if timing is not None and timing.response_end >= 0 and timing.start_time >= 0:
        return timing.response_end - timing.start_time

    if request.response_timestamp is not None:
        return (request.response_timestamp - request.timestamp) * 1000.0

    return None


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
    failure_text: str | None = None


class MonitorStatus(BaseModel):
    """`start_monitor` / `update_filter` の戻り値。"""

    status: Literal["started", "updated"]
    buffer_size: int
    filter: FilterConfig
    cdp_endpoint: str | None = None
    cdp_port: int
    total_captured: int | None = None
    redact_enabled: bool = True
    persist_path: str | None = None
