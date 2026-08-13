"""WebSocket 関連の純粋関数のユニットテスト（§16.3, §16.10）。"""

from __future__ import annotations

from network_monitor_mcp.models import FilterConfig, RedactionConfig, WebSocketFrame
from network_monitor_mcp.monitor import _frame_payload_to_str, should_include_websocket
from network_monitor_mcp.redaction import apply_websocket_redaction


def test_should_include_websocket_all_passes_everything() -> None:
    config = FilterConfig(websocket_url_patterns="all")
    assert should_include_websocket("wss://example.com/socket", config)


def test_should_include_websocket_regex_must_match() -> None:
    config = FilterConfig(websocket_url_patterns=["/chat"])
    assert should_include_websocket("wss://example.com/chat", config)
    assert not should_include_websocket("wss://example.com/other", config)


def test_frame_payload_text_passthrough() -> None:
    text, opcode = _frame_payload_to_str("hello")
    assert text == "hello"
    assert opcode == "text"


def test_frame_payload_binary_becomes_placeholder() -> None:
    text, opcode = _frame_payload_to_str(b"\x00\x01\x02")
    assert opcode == "binary"
    assert "3 bytes" in text


def _make_frame(payload: str) -> WebSocketFrame:
    return WebSocketFrame(
        uuid="1",
        connection_url="wss://example.com/socket",
        direction="sent",
        timestamp=1.0,
        payload=payload,
        opcode="text",
    )


def test_apply_websocket_redaction_masks_json_field() -> None:
    frame = _make_frame('{"token": "abc123"}')
    result = apply_websocket_redaction(frame, mask=True, config=RedactionConfig())

    assert "abc123" not in result.payload
    assert "REDACTED" in result.payload


def test_apply_websocket_redaction_false_returns_raw_copy() -> None:
    frame = _make_frame('{"token": "abc123"}')
    result = apply_websocket_redaction(frame, mask=False, config=RedactionConfig())

    assert result.payload == frame.payload
    assert result is not frame


def test_apply_websocket_redaction_non_json_payload_untouched() -> None:
    frame = _make_frame("plain text frame")
    result = apply_websocket_redaction(frame, mask=True, config=RedactionConfig())

    assert result.payload == "plain text frame"
