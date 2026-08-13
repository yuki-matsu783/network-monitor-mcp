"""`get_recent_websocket_messages` のユニットテスト（§16.3）。"""

from __future__ import annotations

from network_monitor_mcp.models import (
    RedactionConfig,
    StartMonitorOptions,
    WebSocketFrame,
)
from network_monitor_mcp.server import NetworkMonitorMCP


def _make_mcp(redact_enabled: bool = True) -> NetworkMonitorMCP:
    return NetworkMonitorMCP(
        default_options=StartMonitorOptions(redact=RedactionConfig(enabled=redact_enabled))
    )


def _seed_ws(mcp: NetworkMonitorMCP, *frames: WebSocketFrame) -> None:
    for frame in frames:
        mcp._monitor._ws_buffer.append(frame)


async def test_returns_frames_ordered_by_timestamp_desc() -> None:
    mcp = _make_mcp()
    _seed_ws(
        mcp,
        WebSocketFrame(
            uuid="1",
            connection_url="wss://example.com/a",
            direction="sent",
            timestamp=1.0,
            payload="first",
            opcode="text",
        ),
        WebSocketFrame(
            uuid="2",
            connection_url="wss://example.com/a",
            direction="received",
            timestamp=2.0,
            payload="second",
            opcode="text",
        ),
    )

    result = await mcp.get_recent_websocket_messages()

    assert result["total_captured"] == 2
    assert result["messages"][0]["payload"] == "second"


async def test_connection_url_pattern_filters_results() -> None:
    mcp = _make_mcp()
    _seed_ws(
        mcp,
        WebSocketFrame(
            uuid="1",
            connection_url="wss://example.com/chat",
            direction="sent",
            timestamp=1.0,
            payload="hi",
            opcode="text",
        ),
        WebSocketFrame(
            uuid="2",
            connection_url="wss://example.com/metrics",
            direction="sent",
            timestamp=2.0,
            payload="ping",
            opcode="text",
        ),
    )

    result = await mcp.get_recent_websocket_messages(connection_url_pattern="/chat")

    assert result["showing"] == 1
    assert result["messages"][0]["connection_url"] == "wss://example.com/chat"


async def test_redact_masks_json_payload_by_default() -> None:
    mcp = _make_mcp()
    _seed_ws(
        mcp,
        WebSocketFrame(
            uuid="1",
            connection_url="wss://example.com/a",
            direction="sent",
            timestamp=1.0,
            payload='{"token": "abc123"}',
            opcode="text",
        ),
    )

    result = await mcp.get_recent_websocket_messages()
    assert "abc123" not in result["messages"][0]["payload"]

    raw = await mcp.get_recent_websocket_messages(redact=False)
    assert "abc123" in raw["messages"][0]["payload"]


async def test_session_level_disable_wins_over_call_level_enable() -> None:
    mcp = _make_mcp(redact_enabled=False)
    _seed_ws(
        mcp,
        WebSocketFrame(
            uuid="1",
            connection_url="wss://example.com/a",
            direction="sent",
            timestamp=1.0,
            payload='{"token": "abc123"}',
            opcode="text",
        ),
    )

    result = await mcp.get_recent_websocket_messages(redact=True)

    assert "abc123" in result["messages"][0]["payload"]
