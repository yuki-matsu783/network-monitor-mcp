"""機密情報マスキング（設計ドキュメント §16.10）。

`apply_redaction()` は `NetworkRequest` のヘッダ・body を走査し、`RedactionConfig` に
登録された機密フィールドを `"***REDACTED*** (N chars)"` 形式の値に置き換えたコピーを
返す。実際にマスクするかどうか（`mask` 引数）は呼び出し側（`server.py`）が
セッションレベル・呼び出しレベルの両方の設定から合成して決定する（§16.10.1）。
"""

from __future__ import annotations

import json

from network_monitor_mcp.models import NetworkRequest, RedactionConfig, WebSocketFrame


def apply_redaction(
    request: NetworkRequest, mask: bool, config: RedactionConfig
) -> NetworkRequest:
    """`mask=True` のときのみヘッダ・body をマスクしたコピーを返す。

    `mask=False` の場合も（呼び出し側が結果を書き換えても元のバッファに影響しないよう）
    deep copy を返す。
    """
    redacted = request.model_copy(deep=True)
    if not mask:
        return redacted

    redacted.headers = _mask_headers(redacted.headers, config)
    redacted.body = _mask_body(redacted.body, config)

    if redacted.response is not None:
        redacted.response.headers = _mask_headers(redacted.response.headers, config)
        redacted.response.body = _mask_body(redacted.response.body, config)

    return redacted


def apply_websocket_redaction(
    frame: WebSocketFrame, mask: bool, config: RedactionConfig
) -> WebSocketFrame:
    """WebSocket フレームの payload をマスクしたコピーを返す（設計ドキュメント §16.3）。

    フレームには HTTP ヘッダが無いため `header_names` は適用対象外。payload が JSON
    としてパースできる場合のみ `body_field_names` に基づくマスキングを行う（`_mask_body`
    と同じロジックを再利用する）。
    """
    redacted = frame.model_copy(deep=True)
    if not mask:
        return redacted

    masked_payload = _mask_body(redacted.payload, config)
    # payload は非 Optional（str）なので _mask_body の入力も非 None であり、
    # 戻り値も常に str になる（None になるのは入力が None のときのみ）。
    # 敵対的レビュー対応: 以前はこの不変条件を「else redacted.payload」という
    # 到達不能フォールバックで表現していたが、_mask_body の契約が将来変わった場合に
    # 未マスクの生 payload へ静かにフォールバックしてしまう危険があった。契約違反は
    # 例外として顕在化させる。
    assert masked_payload is not None, "_mask_body(str, ...) は None を返さない契約"
    redacted.payload = masked_payload
    return redacted


def _mask_headers(
    headers: dict[str, str] | None, config: RedactionConfig
) -> dict[str, str] | None:
    if headers is None:
        return None

    redact_names = {name.lower() for name in config.header_names}
    return {
        key: (_mask_scalar(value, config.mask) if key.lower() in redact_names else value)
        for key, value in headers.items()
    }


def _mask_body(body: str | None, config: RedactionConfig) -> str | None:
    if body is None:
        return None

    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        # JSON としてパースできない body（バイナリ・multipart 等）はマスキングしない
        # （設計ドキュメント §16.14-4 の既知の制約）。
        return body

    field_names = {name.lower() for name in config.body_field_names}
    masked = _mask_json_value(parsed, field_names, config.mask)

    if masked == parsed:
        # マスク対象フィールドが無かった場合は元の文字列表現をそのまま返し、
        # 無関係な再シリアライズ（キー順・空白の変化）による差分を生まないようにする。
        return body

    return json.dumps(masked, ensure_ascii=False)


def _mask_json_value(value: object, field_names: set[str], mask: str) -> object:
    if isinstance(value, dict):
        return {
            key: (
                _mask_scalar(val, mask)
                if key.lower() in field_names
                else _mask_json_value(val, field_names, mask)
            )
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_mask_json_value(item, field_names, mask) for item in value]
    return value


def _mask_scalar(value: object, mask: str) -> str:
    original_repr = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return f"{mask} ({len(original_repr)} chars)"
