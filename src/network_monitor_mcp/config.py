"""settings.json の探索・読み込み（設計ドキュメント §7.1）。

サーバー起動時に一度だけ実行し、`StartMonitorOptions`（filter / cdp_port /
max_buffer_size を含む）の Python 側デフォルトとして解決する。
exe 化 (PyInstaller) されているか、`python` から直接実行されているかの判定も
本モジュールに集約する。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from network_monitor_mcp.models import StartMonitorOptions

SETTINGS_ENV_VAR = "NETWORK_MONITOR_MCP_CONFIG"
SETTINGS_FILENAME = "settings.json"


class SettingsError(Exception):
    """settings.json の探索・読み込みに失敗した場合に送出する。"""


def resolve_settings_dir() -> Path:
    """settings.json を自動探索する際の基準ディレクトリを決定する。

    - exe 化されている場合（PyInstaller で起動された場合）: exe 本体と同じディレクトリ。
      `sys.frozen` は PyInstaller が実行時に自動でセットする標準的なフラグ。
    - python から直接実行している場合: エントリポイントとして実行された
      `__main__` モジュールの `__file__` と同じディレクトリ。
    - どちらも取れない特殊な起動のされ方（対話モード等）のみカレントディレクトリにフォールバック。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent

    main_module = sys.modules.get("__main__")
    main_file = getattr(main_module, "__file__", None)
    if main_file:
        return Path(main_file).resolve().parent

    return Path.cwd()


def resolve_settings_path() -> Path | None:
    """読み込むべき settings.json のパスを解決する。

    優先順位:
    1. 環境変数 `NETWORK_MONITOR_MCP_CONFIG` で明示的に指定されたパス。
       指定されているのにファイルが存在しない場合は、意図した指定が誤っている
       可能性が高いため黙って無視せずエラーにする。
    2. `resolve_settings_dir()` 直下の `settings.json`（存在する場合のみ）。

    どちらにも該当しなければ None を返す（組み込みデフォルトへのフォールバックを
    呼び出し側に委ねる。この場合はエラーにしない）。
    """
    env_path = os.environ.get(SETTINGS_ENV_VAR)
    if env_path:
        path = Path(env_path)
        if not path.is_file():
            raise SettingsError(
                f"環境変数 {SETTINGS_ENV_VAR} で指定された設定ファイルが見つかりません: {path}"
            )
        return path

    candidate = resolve_settings_dir() / SETTINGS_FILENAME
    return candidate if candidate.is_file() else None


def _read_settings_file(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SettingsError(
            f"設定ファイル {path} を読み込めませんでした: {exc}"
        ) from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SettingsError(
            f"設定ファイル {path} が正しい JSON ではありません: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise SettingsError(
            f"設定ファイル {path} のトップレベルはオブジェクトである必要があります"
        )

    return data


def load_default_start_monitor_options() -> StartMonitorOptions:
    """settings.json を読み込み、組み込みデフォルトに上書きした `StartMonitorOptions` を返す。

    - ファイルが見つからない場合は組み込みデフォルトのみを使用する（エラーにしない）。
    - ファイルが存在するがスキーマ違反の場合は、誤設定に気付けないまま監視が
      想定と違う挙動になるのを防ぐため、黙って無視せず `SettingsError` を送出する。
    - `StartMonitorOptions.model_validate()` はモデルの一部フィールドのみを含む
      JSON でも動作する（未指定のフィールドはモデル既定値にフォールバックする）ため、
      「設定ファイルに書かれた値 > 組み込みデフォルト」のマージが自然に実現できる。
    """
    path = resolve_settings_path()
    if path is None:
        return StartMonitorOptions()

    data = _read_settings_file(path)

    try:
        return StartMonitorOptions.model_validate(data)
    except ValidationError as exc:
        raise SettingsError(f"設定ファイル {path} の内容が不正です: {exc}") from exc
