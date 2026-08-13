"""`get_summary` / `search_requests` のユニットテスト（§16.6, §16.7）。"""

from __future__ import annotations

from network_monitor_mcp.models import (
    FailureInfo,
    NetworkRequest,
    RedactionConfig,
    ResponseInfo,
    StartMonitorOptions,
    TimingInfo,
)
from network_monitor_mcp.server import NetworkMonitorMCP


def _make_mcp(redact_enabled: bool = True) -> NetworkMonitorMCP:
    return NetworkMonitorMCP(
        default_options=StartMonitorOptions(redact=RedactionConfig(enabled=redact_enabled))
    )


def _seed(mcp: NetworkMonitorMCP, *requests: NetworkRequest) -> None:
    for request in requests:
        mcp._monitor._buffer.append(request)


def _timing(start: float, end: float) -> TimingInfo:
    return TimingInfo(
        start_time=start,
        domain_lookup_start=start,
        domain_lookup_end=start,
        connect_start=start,
        connect_end=start,
        secure_connection_start=start,
        request_start=start,
        response_start=start,
        response_end=end,
    )


class TestGetSummary:
    async def test_counts_by_status_class_and_failures(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/ok",
                method="GET",
                timestamp=1.0,
                response=ResponseInfo(status=200, mime_type="application/json", body="{}"),
                response_timestamp=1.1,
            ),
            NetworkRequest(
                uuid="2",
                url="https://example.com/notfound",
                method="GET",
                timestamp=2.0,
                response=ResponseInfo(status=404, mime_type="application/json", body="{}"),
                response_timestamp=2.1,
            ),
            NetworkRequest(
                uuid="3",
                url="https://example.com/down",
                method="GET",
                timestamp=3.0,
                failure=FailureInfo(error_text="net::ERR_CONNECTION_REFUSED", timestamp=3.1),
            ),
        )

        summary = await mcp.get_summary()

        assert summary["total_captured"] == 3
        assert summary["by_status_class"] == {
            "2xx": 1,
            "3xx": 0,
            "4xx": 1,
            "5xx": 0,
            "failed": 1,
        }
        assert summary["error_rate"] == 2 / 3
        assert len(summary["recent_failures"]) == 1
        assert summary["recent_failures"][0]["failure_text"] == "net::ERR_CONNECTION_REFUSED"
        assert summary["time_range"] == {"first": 1.0, "last": 3.0}

    async def test_slowest_prefers_timing_over_response_timestamp(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="fast",
                url="https://example.com/fast",
                method="GET",
                timestamp=0.0,
                response=ResponseInfo(status=200, mime_type="text/plain", body="x"),
                response_timestamp=0.01,
                timing=_timing(0.0, 10.0),  # 10ms
            ),
            NetworkRequest(
                uuid="slow",
                url="https://example.com/slow",
                method="GET",
                timestamp=0.0,
                response=ResponseInfo(status=200, mime_type="text/plain", body="x"),
                response_timestamp=0.02,
                timing=_timing(0.0, 5000.0),  # 5000ms
            ),
        )

        summary = await mcp.get_summary()

        assert summary["slowest"][0]["uuid"] == "slow"

    async def test_body_previews_in_summary_are_redacted_by_default(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/x",
                method="GET",
                timestamp=1.0,
                response=ResponseInfo(
                    status=200,
                    mime_type="application/json",
                    body='{"token": "abc123"}',
                ),
                response_timestamp=1.1,
                timing=_timing(0.0, 100.0),
            ),
        )

        summary = await mcp.get_summary()

        assert "abc123" not in summary["slowest"][0]["response_body_preview"]


class TestSearchRequests:
    async def test_substring_search_is_case_insensitive(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/USERS/42",
                method="GET",
                timestamp=1.0,
            ),
        )

        result = await mcp.search_requests(query="users")

        assert result["matched"] == 1
        assert result["requests"][0]["matched_field"] == "url"

    async def test_regex_search_over_response_body(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/api",
                method="GET",
                timestamp=1.0,
                response=ResponseInfo(
                    status=200, mime_type="application/json", body='{"user_id": "u-123"}'
                ),
                response_timestamp=1.1,
            ),
        )

        result = await mcp.search_requests(query=r"u-\d+", regex=True)

        assert result["matched"] == 1
        assert result["requests"][0]["matched_field"] == "response_body"
        assert "u-123" in result["requests"][0]["snippet"]

    async def test_invalid_regex_raises_tool_error(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        mcp = _make_mcp()

        try:
            await mcp.search_requests(query="[", regex=True)
        except ToolError:
            pass
        else:
            raise AssertionError("expected ToolError for invalid regex")

    async def test_search_cannot_see_through_redaction_by_default(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/api",
                method="POST",
                timestamp=1.0,
                body='{"password": "hunter2"}',
            ),
        )

        result = await mcp.search_requests(query="hunter2")

        assert result["matched"] == 0

    async def test_search_with_redact_false_can_see_raw_values(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            NetworkRequest(
                uuid="1",
                url="https://example.com/api",
                method="POST",
                timestamp=1.0,
                body='{"password": "hunter2"}',
            ),
        )

        result = await mcp.search_requests(query="hunter2", redact=False)

        assert result["matched"] == 1

    async def test_count_limits_results(self) -> None:
        mcp = _make_mcp()
        _seed(
            mcp,
            *(
                NetworkRequest(
                    uuid=str(i),
                    url=f"https://example.com/item/{i}",
                    method="GET",
                    timestamp=float(i),
                )
                for i in range(5)
            ),
        )

        result = await mcp.search_requests(query="item", count=2)

        assert result["matched"] == 2
        assert len(result["requests"]) == 2
