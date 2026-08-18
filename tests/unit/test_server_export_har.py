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


async def test_export_har_entries_are_sorted_by_timestamp() -> None:
    """敵対的レビュー対応の回帰テスト: entries[] はバッファへの追加順（response到達順）
    ではなく、リクエストの開始 timestamp 昇順で並ぶ。"""
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    # わざと「後から開始したが先にバッファへ追加された」順でシードする。
    mcp._monitor._buffer.append(
        NetworkRequest(
            uuid="later-started",
            url="https://example.com/second",
            method="GET",
            timestamp=2.0,
            response=ResponseInfo(status=200, mime_type="text/plain", body="b"),
            response_timestamp=2.1,
        )
    )
    mcp._monitor._buffer.append(
        NetworkRequest(
            uuid="earlier-started",
            url="https://example.com/first",
            method="GET",
            timestamp=1.0,
            response=ResponseInfo(status=200, mime_type="text/plain", body="a"),
            response_timestamp=3.0,  # 開始は先だが完了は後（遅いリクエスト）
        )
    )

    result = await mcp.export_har()
    urls = [e["request"]["url"] for e in result["har"]["log"]["entries"]]

    assert urls == ["https://example.com/first", "https://example.com/second"]


async def test_export_har_writes_file_when_path_given(tmp_path: Path) -> None:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    _seed(mcp)
    out_path = tmp_path / "capture.har"

    result = await mcp.export_har(path=str(out_path))

    assert result["har"] is None
    assert result["path"] == str(out_path)
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["log"]["entries"][0]["request"]["method"] == "POST"
