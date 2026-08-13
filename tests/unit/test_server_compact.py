"""`server._to_compact` の変換ロジックのユニットテスト（§16.2 failure_text 追加分）。"""

from __future__ import annotations

from network_monitor_mcp.models import FailureInfo, NetworkRequest, ResponseInfo
from network_monitor_mcp.server import _to_compact


def test_compact_includes_failure_text_when_response_missing() -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/x",
        method="GET",
        timestamp=1.0,
        failure=FailureInfo(error_text="net::ERR_CONNECTION_REFUSED", timestamp=1.5),
    )

    compact = _to_compact(request)

    assert compact.failure_text == "net::ERR_CONNECTION_REFUSED"
    assert compact.status is None


def test_compact_omits_failure_text_on_success() -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/x",
        method="GET",
        timestamp=1.0,
        response=ResponseInfo(status=200, mime_type="application/json", body="{}"),
        response_timestamp=1.5,
    )

    compact = _to_compact(request)

    assert compact.failure_text is None
    assert compact.status == 200
