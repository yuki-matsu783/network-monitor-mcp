"""`NetworkMonitorMCP.export_har` のユニットテスト（§16.9）。"""

from __future__ import annotations

import json
from pathlib import Path

from network_monitor_mcp.models import NetworkRequest, ResponseInfo, StartMonitorOptions
from network_monitor_mcp.server import NetworkMonitorMCP


def _seed(mcp: NetworkMonitorMCP) -> None:
    request = NetworkRequest(
        uuid="1",
        url="https://example.com/api",
        method="POST",
        headers={"Authorization": "Bearer secret-token"},
        timestamp=1.0,
        body='{"password": "hunter2"}',
        response=ResponseInfo(status=200, mime_type="application/json", body="{}"),
        response_timestamp=1.1,
    )
    mcp._monitor._buffer.append(request)


async def test_export_har_inline_when_no_path() -> None:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    _seed(mcp)

    result = await mcp.export_har()

    assert result["path"] is None
    assert result["entry_count"] == 1
    assert result["har"]["log"]["entries"][0]["request"]["method"] == "POST"


async def test_export_har_masks_secrets_by_default() -> None:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    _seed(mcp)

    result = await mcp.export_har()
    entry = result["har"]["log"]["entries"][0]
    headers = {h["name"]: h["value"] for h in entry["request"]["headers"]}

    assert "hunter2" not in entry["request"]["postData"]["text"]
    assert headers["Authorization"].startswith("***REDACTED***")


async def test_export_har_redact_false_keeps_raw_values() -> None:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    _seed(mcp)

    result = await mcp.export_har(redact=False)
    entry = result["har"]["log"]["entries"][0]

    assert "hunter2" in entry["request"]["postData"]["text"]


async def test_export_har_writes_file_when_path_given(tmp_path: Path) -> None:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    _seed(mcp)
    out_path = tmp_path / "capture.har"

    result = await mcp.export_har(path=str(out_path))

    assert result["har"] is None
    assert result["path"] == str(out_path)
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["log"]["entries"][0]["request"]["method"] == "POST"
