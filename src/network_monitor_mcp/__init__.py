"""network-monitor-mcp-py エントリポイント。

`NetworkMonitorMCP` インスタンスを作り stdio で起動するだけの薄いエントリポイント
（設計ドキュメント §6）。
"""

from __future__ import annotations

from network_monitor_mcp.server import NetworkMonitorMCP


def main() -> None:
    NetworkMonitorMCP().run()


__all__ = ["main"]
