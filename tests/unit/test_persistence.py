"""バッファのファイル永続化（JSONL）のユニットテスト（§16.11）。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from network_monitor_mcp.models import FilterConfig, NetworkRequest, RedactionConfig
from network_monitor_mcp.monitor import NetworkMonitor
from tests.unit._playwright_fakes import (
    FakeBrowser,
    FakeContext,
    FakePage,
    FakeWebSocket,
)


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


def test_persist_open_failure_leaves_monitor_inactive_and_retriable(tmp_path: Path) -> None:
    """敵対的レビュー対応の回帰テスト: 永続化ファイルの open に失敗しても
    `is_active` は False のままになり、同じ browser への再試行が機能する
    （以前は `self._browser` を先にセットしていたため、失敗後も `is_active=True` の
    まま固着し、再試行しても `NetworkMonitor.start()` が呼ばれなくなっていた）。"""
    bad_path = tmp_path / "no-such-directory" / "out.jsonl"
    monitor = NetworkMonitor()
    browser = FakeBrowser()

    with pytest.raises(OSError):
        monitor.start(
            browser,  # type: ignore[arg-type]
            FilterConfig(),
            max_buffer_size=30,
            persist_path=str(bad_path),
            redact_config=RedactionConfig(),
        )

    assert monitor.is_active is False

    # 有効な設定で同じ browser に対して再試行できる。
    monitor.start(browser, FilterConfig(), max_buffer_size=30)  # type: ignore[arg-type]
    assert monitor.is_active is True
    monitor.stop()


async def test_websocket_frames_are_persisted(tmp_path: Path) -> None:
    """敵対的レビュー対応の回帰テスト: WebSocket フレームも HTTP と同様に
    JSONL に永続化される（以前は HTTP のみで WS は一切書かれなかった）。"""
    out_path = tmp_path / "capture.jsonl"
    ctx = FakeContext()
    page = FakePage(ctx)
    ctx.pages = [page]
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(
        browser,  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(),
    )

    ws = FakeWebSocket("wss://example.com/socket")
    await page.emit("websocket", ws)
    await ws.emit("framesent", '{"token": "abc123"}')
    monitor.stop()

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "abc123" not in lines[0]
    assert "REDACTED" in lines[0]


def test_configure_switches_persist_path_and_closes_old_file(tmp_path: Path) -> None:
    """敵対的レビュー対応の回帰テスト: 既監視中に `configure()` で `persist_path` を
    変更すると、古いファイルは閉じられ新しいファイルが開かれる。"""
    path_a = tmp_path / "a.jsonl"
    path_b = tmp_path / "b.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(path_a),
        redact_config=RedactionConfig(),
    )
    file_a = monitor._persist_file
    assert monitor.persist_path == str(path_a)

    monitor.configure(FilterConfig(), 30, 100, str(path_b), RedactionConfig())

    assert file_a is not None
    assert file_a.closed
    assert monitor.persist_path == str(path_b)
    monitor.stop()


def test_configure_same_persist_path_does_not_reopen_file(tmp_path: Path) -> None:
    """`configure()` を同じ `persist_path` で呼んでもファイルは開き直さず、
    マスク設定だけが更新される。"""
    path_a = tmp_path / "a.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(path_a),
        redact_config=RedactionConfig(enabled=True),
    )
    file_before = monitor._persist_file

    monitor.configure(FilterConfig(), 30, 100, str(path_a), RedactionConfig(enabled=False))

    assert monitor._persist_file is file_before
    assert monitor.redact_config_for_persist.enabled is False
    monitor.stop()


def test_configure_also_resizes_buffers_without_reattaching_listeners(tmp_path: Path) -> None:
    """`configure()` は browser への再接続なしに `max_buffer_size`/`max_ws_buffer_size`
    を反映する（敵対的レビュー対応: 以前は既監視中の再 `start_monitor` 呼び出しで
    これらの変更が黙って無視されていた）。"""
    ctx = FakeContext()
    browser = FakeBrowser(contexts=[ctx])
    monitor = NetworkMonitor()
    monitor.start(browser, FilterConfig(), max_buffer_size=5)  # type: ignore[arg-type]
    assert set(monitor.contexts) == {ctx}

    monitor.configure(FilterConfig(), 10, 200, None, RedactionConfig())

    assert monitor.max_buffer_size == 10
    assert monitor.max_ws_buffer_size == 200
    # リスナーは張り直されていない（同じ context のまま）。
    assert set(monitor.contexts) == {ctx}
    monitor.stop()


def test_persist_file_lock_serializes_writes_and_close(tmp_path: Path) -> None:
    """敵対的レビュー対応の回帰テスト: バックグラウンドスレッドからの書き込みと
    `stop()`（close）が競合しても `ValueError: I/O operation on closed file` が
    漏れないことを、実スレッドで確認する。"""
    out_path = tmp_path / "capture.jsonl"
    monitor = NetworkMonitor()
    monitor.start(
        FakeBrowser(),  # type: ignore[arg-type]
        FilterConfig(),
        max_buffer_size=30,
        persist_path=str(out_path),
        redact_config=RedactionConfig(),
    )

    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(200):
                monitor._append_persist_line(f"line-{i}\n")
        except BaseException as exc:  # noqa: BLE001 - テストでは例外の有無だけを見る
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for t in threads:
        t.start()
    monitor._close_persist_file()
    for t in threads:
        t.join()

    assert errors == []
