"""`NetworkMonitorMCP.start_monitor` の敵対的レビュー対応の回帰テスト。

`_cdp`（`CdpClient`）を `FakeCdpClient` に差し替えることで、実際の CDP 接続を
行わずに `start_monitor` の分岐ロジック（`NetworkMonitor.start()` vs `configure()`、
`self._redact_config` の更新タイミング）を検証する。
"""

from __future__ import annotations

from network_monitor_mcp.cdp import CdpConnectionError
from network_monitor_mcp.models import (
    FilterConfig,
    RedactionConfig,
    StartMonitorOptions,
)
from network_monitor_mcp.server import NetworkMonitorMCP
from tests.unit._playwright_fakes import FakeBrowser, FakeCdpClient, FakeContext


def _make_mcp_with_fake_cdp() -> tuple[NetworkMonitorMCP, FakeCdpClient, FakeBrowser]:
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())
    browser = FakeBrowser(contexts=[FakeContext()])
    fake_cdp = FakeCdpClient(browser)
    mcp._cdp = fake_cdp  # type: ignore[assignment]
    return mcp, fake_cdp, browser


async def test_second_call_on_same_browser_uses_configure_not_start() -> None:
    """敵対的レビュー対応の回帰テスト: 同一 browser への再呼び出しで
    filter/persist_path 等の変更が黙って無視されないこと。"""
    mcp, _fake_cdp, browser = _make_mcp_with_fake_cdp()

    await mcp.start_monitor(filter=FilterConfig(url_include_patterns=["/first"]))
    assert mcp._monitor.filter.url_include_patterns == ["/first"]
    contexts_after_first_call = set(mcp._monitor.contexts)

    await mcp.start_monitor(filter=FilterConfig(url_include_patterns=["/second"]))

    assert mcp._monitor.filter.url_include_patterns == ["/second"]
    # リスナーは張り直されていない（同じ context セットのまま）。
    assert set(mcp._monitor.contexts) == contexts_after_first_call
    assert mcp._monitor.browser is browser


async def test_redact_config_stays_in_sync_with_persistence_across_reconfigure(
    tmp_path,
) -> None:
    """敵対的レビュー対応の回帰テスト（最重要指摘）: 同一 browser への再呼び出しで
    `redact` を変更した場合、`self._redact_config`（読み取り用）と
    `NetworkMonitor` 側の永続化用マスク設定が食い違わないこと。"""
    mcp, _fake_cdp, _browser = _make_mcp_with_fake_cdp()
    out_path = tmp_path / "capture.jsonl"

    await mcp.start_monitor(
        persist_path=str(out_path), redact=RedactionConfig(enabled=False)
    )
    assert mcp._redact_config.enabled is False
    assert mcp._monitor.redact_config_for_persist.enabled is False

    await mcp.start_monitor(redact=RedactionConfig(enabled=True))

    assert mcp._redact_config.enabled is True
    assert mcp._monitor.redact_config_for_persist.enabled is True  # 以前はここが食い違った

    await mcp.stop_monitor()


async def test_failed_connect_does_not_mutate_redact_config() -> None:
    """敵対的レビュー対応の回帰テスト: CDP 接続に失敗した場合、
    `self._redact_config` に副作用を残してはならない。"""
    mcp = NetworkMonitorMCP(default_options=StartMonitorOptions())

    class FailingCdpClient:
        cdp_endpoint = None
        cdp_port = 9222

        async def connect(self, port: int):
            raise CdpConnectionError("boom")

        async def disconnect(self) -> None:
            pass

    mcp._cdp = FailingCdpClient()  # type: ignore[assignment]
    original_redact = mcp._redact_config

    from mcp.server.mcpserver.exceptions import ToolError

    try:
        await mcp.start_monitor(redact=RedactionConfig(enabled=False))
    except ToolError:
        pass
    else:
        raise AssertionError("expected ToolError for failed CDP connection")

    assert mcp._redact_config is original_redact
