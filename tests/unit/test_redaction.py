"""`redaction.py` のユニットテスト（設計ドキュメント §16.10）。"""

from __future__ import annotations

from network_monitor_mcp.models import NetworkRequest, RedactionConfig, ResponseInfo
from network_monitor_mcp.redaction import apply_redaction


def _make_request(**overrides: object) -> NetworkRequest:
    defaults: dict[str, object] = {
        "uuid": "00000000-0000-4000-8000-000000000000",
        "url": "https://example.com/api",
        "method": "POST",
        "headers": {"Authorization": "Bearer secret-token", "Content-Type": "application/json"},
        "timestamp": 1.0,
        "body": '{"password": "hunter2", "username": "alice"}',
    }
    defaults.update(overrides)
    return NetworkRequest(**defaults)


def test_mask_false_returns_unmodified_deep_copy() -> None:
    request = _make_request()
    result = apply_redaction(request, mask=False, config=RedactionConfig())

    assert result.headers == request.headers
    assert result.body == request.body
    assert result is not request  # deep copy


def test_mask_true_redacts_header_case_insensitively() -> None:
    request = _make_request()
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.headers is not None
    assert result.headers["Authorization"] == "***REDACTED*** (19 chars)"
    assert result.headers["Content-Type"] == "application/json"


def test_mask_true_redacts_json_body_field_case_insensitively() -> None:
    request = _make_request(body='{"Password": "hunter2", "username": "alice"}')
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.body is not None
    assert '"Password": "***REDACTED*** (7 chars)"' in result.body
    assert '"username": "alice"' in result.body


def test_mask_true_redacts_nested_json_fields() -> None:
    request = _make_request(body='{"user": {"token": "abcd1234"}}')
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.body is not None
    assert '"token": "***REDACTED***' in result.body


def test_non_json_body_is_left_untouched() -> None:
    request = _make_request(body="not-json-at-all")
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.body == "not-json-at-all"


def test_body_without_sensitive_fields_is_returned_unchanged_string() -> None:
    original_body = '{"username":   "alice"}'  # 不自然な空白を含む＝再シリアライズされたら壊れる
    request = _make_request(body=original_body)
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.body == original_body


def test_response_headers_and_body_are_also_redacted() -> None:
    request = _make_request(
        response=ResponseInfo(
            status=200,
            headers={"Set-Cookie": "session=abc123"},
            mime_type="application/json",
            body='{"access_token": "xyz"}',
        )
    )
    result = apply_redaction(request, mask=True, config=RedactionConfig())

    assert result.response is not None
    assert result.response.headers is not None
    assert result.response.headers["Set-Cookie"].startswith("***REDACTED***")
    assert result.response.body is not None
    assert '"access_token": "***REDACTED***' in result.response.body


def test_custom_field_names_are_respected() -> None:
    config = RedactionConfig(
        header_names=["x-internal-id"], body_field_names=["ssn"], mask="[HIDDEN]"
    )
    request = _make_request(
        headers={"X-Internal-Id": "1234", "Authorization": "Bearer secret-token"},
        body='{"ssn": "123-45-6789", "password": "hunter2"}',
    )
    result = apply_redaction(request, mask=True, config=config)

    assert result.headers is not None
    assert result.headers["X-Internal-Id"] == "[HIDDEN] (4 chars)"
    # config で指定していないヘッダはマスクされない
    assert result.headers["Authorization"] == "Bearer secret-token"
    assert result.body is not None
    assert '"ssn": "[HIDDEN]' in result.body
    # config で指定していない body フィールドはマスクされない
    assert '"password": "hunter2"' in result.body
