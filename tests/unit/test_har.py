"""`har.py` のユニットテスト（§16.9）。"""

from __future__ import annotations

from network_monitor_mcp.har import build_har
from network_monitor_mcp.models import (
    FailureInfo,
    NetworkRequest,
    ResponseInfo,
    TimingInfo,
)


def test_build_har_top_level_shape() -> None:
    har = build_har([])

    assert har["log"]["version"] == "1.2"
    assert har["log"]["creator"]["name"] == "network-monitor-mcp"
    assert har["log"]["entries"] == []


def test_successful_request_maps_method_url_status_and_bodies() -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/api",
        method="POST",
        headers={"Content-Type": "application/json"},
        timestamp=1_700_000_000.0,
        body='{"a": 1}',
        response=ResponseInfo(
            status=201,
            headers={"Content-Type": "application/json"},
            mime_type="application/json",
            body='{"ok": true}',
        ),
        response_timestamp=1_700_000_000.5,
    )

    har = build_har([request])
    entry = har["log"]["entries"][0]

    assert entry["request"]["method"] == "POST"
    assert entry["request"]["url"] == "https://example.com/api"
    assert entry["request"]["postData"]["text"] == '{"a": 1}'
    assert entry["request"]["postData"]["mimeType"] == "application/json"
    assert entry["response"]["status"] == 201
    assert entry["response"]["content"]["text"] == '{"ok": true}'
    assert entry["time"] == 500.0  # 0.5 秒 = 500ms
    assert entry["startedDateTime"].startswith("2023-")  # 1_700_000_000 は 2023 年


def test_failed_request_becomes_status_zero_pseudo_response() -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/down",
        method="GET",
        timestamp=1.0,
        failure=FailureInfo(error_text="net::ERR_CONNECTION_REFUSED", timestamp=1.1),
    )

    har = build_har([request])
    entry = har["log"]["entries"][0]

    assert entry["response"]["status"] == 0
    assert entry["response"]["statusText"] == "net::ERR_CONNECTION_REFUSED"


def test_timings_use_minus_one_when_timing_missing() -> None:
    request = NetworkRequest(
        uuid="1", url="https://example.com/x", method="GET", timestamp=1.0
    )

    har = build_har([request])
    timings = har["log"]["entries"][0]["timings"]

    assert timings == {
        "blocked": -1,
        "dns": -1,
        "connect": -1,
        "send": -1,
        "wait": -1,
        "receive": -1,
        "ssl": -1,
    }


def test_timings_computed_from_timing_info() -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/x",
        method="GET",
        timestamp=1.0,
        timing=TimingInfo(
            start_time=0.0,
            domain_lookup_start=0.0,
            domain_lookup_end=5.0,
            connect_start=5.0,
            connect_end=15.0,
            secure_connection_start=10.0,
            request_start=15.0,
            response_start=20.0,
            response_end=30.0,
        ),
    )

    har = build_har([request])
    timings = har["log"]["entries"][0]["timings"]

    assert timings["dns"] == 5.0
    assert timings["connect"] == 10.0
    assert timings["wait"] == 5.0
    assert timings["receive"] == 10.0
    assert timings["ssl"] == 5.0  # connect_end(15) - secure_connection_start(10)


def test_headers_none_becomes_empty_list_not_error() -> None:
    request = NetworkRequest(
        uuid="1", url="https://example.com/x", method="GET", timestamp=1.0, headers=None
    )

    har = build_har([request])

    assert har["log"]["entries"][0]["request"]["headers"] == []


def test_body_size_uses_utf8_byte_length_not_char_count() -> None:
    """敵対的レビュー対応の回帰テスト: HAR 1.2 の bodySize/content.size は
    UTF-8 バイト数でなければならない（Python の len(str) はコードポイント数）。"""
    japanese_body = '{"name": "田中太郎"}'  # 非 ASCII を含む
    expected_bytes = len(japanese_body.encode("utf-8"))
    assert expected_bytes != len(japanese_body)  # 前提: バイト数と文字数が異なる

    request = NetworkRequest(
        uuid="1",
        url="https://example.com/x",
        method="POST",
        timestamp=1.0,
        body=japanese_body,
        response=ResponseInfo(
            status=200, mime_type="application/json", body=japanese_body
        ),
        response_timestamp=1.1,
    )

    har = build_har([request])
    entry = har["log"]["entries"][0]

    assert entry["request"]["bodySize"] == expected_bytes
    assert entry["response"]["bodySize"] == expected_bytes
    assert entry["response"]["content"]["size"] == expected_bytes


def test_duration_prefers_timing_over_timestamp_diff() -> None:
    """敵対的レビュー対応の回帰テスト: `time` フィールドは（server.py の
    get_summary と同じ）`request_duration_ms` 経由で `timing` を優先する。"""
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/x",
        method="GET",
        timestamp=0.0,
        response=ResponseInfo(status=200, mime_type="text/plain", body="x"),
        response_timestamp=100.0,  # タイムスタンプ差だけなら 100000ms
        timing=TimingInfo(
            start_time=0.0,
            domain_lookup_start=0.0,
            domain_lookup_end=0.0,
            connect_start=0.0,
            connect_end=0.0,
            secure_connection_start=0.0,
            request_start=0.0,
            response_start=0.0,
            response_end=42.0,
        ),
    )

    har = build_har([request])

    assert har["log"]["entries"][0]["time"] == 42.0
