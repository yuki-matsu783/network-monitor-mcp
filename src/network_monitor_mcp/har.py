"""HAR (HTTP Archive) 1.2 形式へのエクスポート（設計ドキュメント §16.9）。

WebSocket フレーム（§16.3）は HAR 1.2 の標準スキーマで表現できないため対象外
（§16.13）。呼び出し側（`server.py`）で既にマスク済み（§16.10）の `NetworkRequest`
を渡す前提とし、本モジュール自体はマスキングに関与しない。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from network_monitor_mcp.models import NetworkRequest, TimingInfo, request_duration_ms

HAR_VERSION = "1.2"
CREATOR_NAME = "network-monitor-mcp"
CREATOR_VERSION = "0.1.0"


def build_har(requests: list[NetworkRequest]) -> dict[str, Any]:
    """バッファ内の `NetworkRequest` 群を HAR 1.2 のトップレベル (`log`) オブジェクトに変換する。"""
    return {
        "log": {
            "version": HAR_VERSION,
            "creator": {"name": CREATOR_NAME, "version": CREATOR_VERSION},
            "entries": [_to_har_entry(r) for r in requests],
        }
    }


def _to_har_entry(request: NetworkRequest) -> dict[str, Any]:
    return {
        "startedDateTime": datetime.fromtimestamp(request.timestamp, tz=UTC).isoformat(),
        "time": request_duration_ms(request) or 0.0,
        "request": _to_har_request(request),
        "response": _to_har_response(request),
        "cache": {},
        "timings": _to_har_timings(request.timing),
    }


def _to_har_request(request: NetworkRequest) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "method": request.method,
        "url": request.url,
        "httpVersion": "HTTP/1.1",
        "cookies": [],
        "headers": _to_har_headers(request.headers),
        "queryString": [],
        "headersSize": -1,
        "bodySize": _byte_len(request.body),
    }
    if request.body is not None:
        entry["postData"] = {
            "mimeType": _content_type(request.headers) or "",
            "text": request.body,
        }
    return entry


def _to_har_response(request: NetworkRequest) -> dict[str, Any]:
    if request.response is not None:
        response = request.response
        body = response.body or ""
        return {
            "status": response.status,
            "statusText": "",
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": _to_har_headers(response.headers),
            "content": {
                "size": _byte_len(body),
                "mimeType": response.mime_type,
                "text": body,
            },
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": _byte_len(body),
        }

    # response に到達しなかったリクエスト（§16.2）。HAR は response が必須のフィールドの
    # ため、多くの HAR viewer の慣習に合わせて status=0 の擬似レスポンスで表現する。
    error_text = (
        request.failure.error_text if request.failure is not None else "unknown error"
    )
    return {
        "status": 0,
        "statusText": error_text,
        "httpVersion": "",
        "cookies": [],
        "headers": [],
        "content": {"size": 0, "mimeType": "", "text": ""},
        "redirectURL": "",
        "headersSize": -1,
        "bodySize": -1,
    }


def _to_har_headers(headers: dict[str, str] | None) -> list[dict[str, str]]:
    if not headers:
        return []
    return [{"name": name, "value": value} for name, value in headers.items()]


def _content_type(headers: dict[str, str] | None) -> str | None:
    if not headers:
        return None
    for name, value in headers.items():
        if name.lower() == "content-type":
            return value
    return None


def _byte_len(text: str | None) -> int:
    """HAR 1.2 の `bodySize`/`content.size` は UTF-8 バイト数で計算する（敵対的レビュー
    対応: 以前は Python の `len(str)`＝Unicode コードポイント数を使っており、日本語等の
    非 ASCII 文字を含む body でサイズが実際より小さく報告されていた）。"""
    if text is None:
        return 0
    return len(text.encode("utf-8"))


def _to_har_timings(timing: TimingInfo | None) -> dict[str, float]:
    """`TimingInfo` を HAR の `timings` オブジェクトにマッピングする（設計ドキュメント §16.9）。

    Playwright の `ResourceTiming` は HAR の `timings` と 1:1 に対応しないため、
    計測不可能な区間（`blocked` / `send`）は HAR 仕様上の「計測不可」を表す `-1` を使う。
    """
    if timing is None:
        return {
            "blocked": -1,
            "dns": -1,
            "connect": -1,
            "send": -1,
            "wait": -1,
            "receive": -1,
            "ssl": -1,
        }

    def delta(end: float, start: float) -> float:
        return end - start if end >= 0 and start >= 0 else -1

    return {
        "blocked": -1,
        "dns": delta(timing.domain_lookup_end, timing.domain_lookup_start),
        "connect": delta(timing.connect_end, timing.connect_start),
        "send": -1,
        "wait": delta(timing.response_start, timing.request_start),
        "receive": delta(timing.response_end, timing.response_start),
        "ssl": delta(timing.connect_end, timing.secure_connection_start),
    }
