"""`NetworkMonitorMCP` の呼び出しレベル/セッションレベルのマスク合成テスト（§16.10.1）。

`start_monitor` は実際の Chrome 接続を必要とするため、ここではブラウザ接続を経由せず
`NetworkMonitor` の内部バッファへ直接テストデータを積んでツールハンドラを検証する。
"""

from __future__ import annotations

import pytest

from network_monitor_mcp.models import (
    NetworkRequest,
    RedactionConfig,
    StartMonitorOptions,
)
from network_monitor_mcp.server import NetworkMonitorMCP


def _seed_request(mcp: NetworkMonitorMCP) -> str:
    request = NetworkRequest(
        uuid="11111111-1111-4111-8111-111111111111",
        url="https://example.com/api",
        method="POST",
        headers={"Authorization": "Bearer secret-token"},
        timestamp=1.0,
        body='{"password": "hunter2"}',
    )
    # start_monitor（ブラウザ接続）を経由せず、バッファへ直接投入する。
    mcp._monitor._buffer.append(request)
    return request.uuid


@pytest.mark.parametrize(
    ("session_enabled", "call_redact", "expect_masked"),
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ],
)
async def test_get_recent_requests_respects_both_levels(
    session_enabled: bool, call_redact: bool, expect_masked: bool
) -> None:
    mcp = NetworkMonitorMCP(
        default_options=StartMonitorOptions(redact=RedactionConfig(enabled=session_enabled))
    )
    _seed_request(mcp)

    result = await mcp.get_recent_requests(redact=call_redact)
    body_preview = result["requests"][0]["request_body_preview"]

    if expect_masked:
        assert "hunter2" not in body_preview
        assert "REDACTED" in body_preview
    else:
        assert "hunter2" in body_preview


@pytest.mark.parametrize(
    ("session_enabled", "call_redact", "expect_masked"),
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
    ],
)
async def test_get_request_detail_respects_both_levels(
    session_enabled: bool, call_redact: bool, expect_masked: bool
) -> None:
    mcp = NetworkMonitorMCP(
        default_options=StartMonitorOptions(redact=RedactionConfig(enabled=session_enabled))
    )
    target_uuid = _seed_request(mcp)

    result = await mcp.get_request_detail(target_uuid, include_headers=True, redact=call_redact)

    if expect_masked:
        assert "hunter2" not in result["body"]
        assert result["headers"]["Authorization"].startswith("***REDACTED***")
    else:
        assert "hunter2" in result["body"]
        assert result["headers"]["Authorization"] == "Bearer secret-token"


async def test_start_monitor_option_seeds_session_redact_config() -> None:
    mcp = NetworkMonitorMCP(
        default_options=StartMonitorOptions(redact=RedactionConfig(enabled=False))
    )

    # _status() は cdp_port 確定前（start_monitor で実際に接続する前）は呼べないため、
    # ここではセッションレベルのマスク設定がコンストラクタ時点で正しく反映されているかのみ検証する。
    assert mcp._redact_config.enabled is False
