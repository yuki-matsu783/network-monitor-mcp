"""`monitor.py` のフィルタ判定・タイミング変換ロジックのユニットテスト。

Playwright への実接続は行わず、純粋関数のみを対象にする（設計ドキュメント §13 の方針）。
"""

from __future__ import annotations

from network_monitor_mcp.models import FilterConfig
from network_monitor_mcp.monitor import (
    _timing_from_playwright,
    should_include_by_content_type,
    should_include_by_status,
    should_include_by_url_and_method,
)


def test_url_pattern_all_passes_everything() -> None:
    config = FilterConfig(url_include_patterns="all")
    assert should_include_by_url_and_method("https://example.com/x", "GET", config)


def test_url_pattern_regex_must_match() -> None:
    config = FilterConfig(url_include_patterns=["/api/"])
    assert should_include_by_url_and_method("https://example.com/api/users", "GET", config)
    assert not should_include_by_url_and_method("https://example.com/static/x.js", "GET", config)


def test_invalid_regex_pattern_is_skipped_not_fatal() -> None:
    config = FilterConfig(url_include_patterns=["["])  # 不正な正規表現
    assert not should_include_by_url_and_method("https://example.com/x", "GET", config)


def test_methods_filter() -> None:
    config = FilterConfig(methods=["POST"])
    assert should_include_by_url_and_method("https://example.com/x", "POST", config)
    assert not should_include_by_url_and_method("https://example.com/x", "GET", config)


def test_methods_none_allows_all() -> None:
    config = FilterConfig(methods=None)
    assert should_include_by_url_and_method("https://example.com/x", "DELETE", config)


def test_content_type_all_passes_everything() -> None:
    config = FilterConfig(content_types="all")
    assert should_include_by_content_type("text/html", config)
    assert should_include_by_content_type(None, config)


def test_content_type_empty_list_excludes_everything() -> None:
    config = FilterConfig(content_types=[])
    assert not should_include_by_content_type("application/json", config)


def test_content_type_partial_match() -> None:
    config = FilterConfig(content_types=["application/json"])
    assert should_include_by_content_type("application/json; charset=utf-8", config)
    assert not should_include_by_content_type("text/html", config)
    assert not should_include_by_content_type(None, config)


def test_status_codes_none_allows_all() -> None:
    config = FilterConfig(status_codes=None)
    assert should_include_by_status(200, config)
    assert should_include_by_status(500, config)


def test_status_codes_restricts_to_list() -> None:
    config = FilterConfig(status_codes=[404, 500])
    assert should_include_by_status(404, config)
    assert not should_include_by_status(200, config)


def test_timing_from_playwright_maps_camel_case_to_snake_case() -> None:
    raw = {
        "startTime": 1.0,
        "domainLookupStart": 2.0,
        "domainLookupEnd": 3.0,
        "connectStart": 4.0,
        "connectEnd": 5.0,
        "secureConnectionStart": 6.0,
        "requestStart": 7.0,
        "responseStart": 8.0,
        "responseEnd": 9.0,
    }
    timing = _timing_from_playwright(raw)

    assert timing is not None
    assert timing.start_time == 1.0
    assert timing.response_end == 9.0


def test_timing_from_playwright_missing_fields_default_to_minus_one() -> None:
    timing = _timing_from_playwright({"startTime": 1.0})

    assert timing is not None
    assert timing.response_end == -1


def test_timing_from_playwright_none_returns_none() -> None:
    assert _timing_from_playwright(None) is None
    assert _timing_from_playwright({}) is None
