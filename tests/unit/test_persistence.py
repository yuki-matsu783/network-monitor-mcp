"""バッファのファイル永続化（JSONL）のユニットテスト（§16.11）。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from network_monitor_mcp.models import FilterConfig, NetworkRequest, RedactionConfig
from network_monitor_mcp.monitor import NetworkMonitor


class FakeBrowser:
    """`NetworkMonitor.start()` が必要とする最小限のインターフェースのみ持つフェイク。"""

    def __init__(self) -> None:
        self.contexts: list = []
        self._listeners: dict[str, list[Callable]] = {}

    def on(self, event: str, handler: Callable) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Callable) -> None:
        self._listeners.get(event, []).remove(handler)


def _make_request(**overrides: object) -> NetworkRequest:
    defaults: dict[str, object] = {
        "uuid": "1",
        "url": "https://example.com/api",
        "method": "POST",
        "headers": {"Authorization": "Bearer secret-token"},
        "timestamp": 1.0,
        "body": '{"password": "hunter2"}',
    }
    defaults.update(overrides)
    return NetworkRequest(**defaults)


async def test_persist_writes_masked_jsonl_line_by_default(tmp_path: Path) -> None:
    out_path = tmp_path / "capture.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(enabled=True),
    )

    await monitor._persist_if_needed(_make_request())
    monitor.stop()  # ファイルをクローズしてフラッシュを確定させる

    content = out_path.read_text(encoding="utf-8")
    assert "hunter2" not in content
    assert "REDACTED" in content


async def test_persist_writes_raw_when_session_redact_disabled(tmp_path: Path) -> None:
    out_path = tmp_path / "capture.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(enabled=False),
    )

    await monitor._persist_if_needed(_make_request())
    monitor.stop()

    content = out_path.read_text(encoding="utf-8")
    assert "hunter2" in content


async def test_persist_appends_multiple_records_as_separate_lines(tmp_path: Path) -> None:
    out_path = tmp_path / "capture.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(),
    )

    await monitor._persist_if_needed(_make_request(uuid="1"))
    await monitor._persist_if_needed(_make_request(uuid="2"))
    monitor.stop()

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


async def test_no_persist_path_means_no_file_written(tmp_path: Path) -> None:
    monitor = NetworkMonitor()
    monitor.start(FakeBrowser(), FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    # persist_path 未指定なので、_persist_if_needed は何もせず正常終了する。
    await monitor._persist_if_needed(_make_request())
    monitor.stop()

    assert list(tmp_path.iterdir()) == []


async def test_restarting_monitor_closes_previous_persist_file(tmp_path: Path) -> None:
    out_path = tmp_path / "capture.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(),
    )
    first_file = monitor._persist_file

    # 2 回目の start() は内部で stop() を呼ぶため、直前のファイルハンドルは閉じられる。
    monitor.start(FakeBrowser(), FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]

    assert first_file is not None
    assert first_file.closed
    monitor.stop()
