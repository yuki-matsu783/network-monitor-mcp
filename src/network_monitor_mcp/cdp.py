"""既存 Chrome への CDP 接続処理（参考実装の `browser.ts` 相当）。

参考実装と異なり、本ツールは新規ブラウザを **起動しない**。既に
`--remote-debugging-port` 付きで起動済みの Chrome に Playwright 経由で
接続するだけである（設計ドキュメント §5）。
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request

from playwright.async_api import Browser, Playwright, async_playwright

CDP_VERSION_ENDPOINT_TIMEOUT_SECONDS = 5.0


class CdpConnectionError(Exception):
    """既存 Chrome への CDP 接続に失敗した場合に送出する。

    MCP ツールハンドラ側で catch し、`CallToolResult` としてユーザーに復旧手順を
    含むメッセージを返す（例外を投げっぱなしにしない。§5.3）。
    """


class CdpClient:
    """既存 Chrome への CDP 接続を保持するクライアント。

    §5.4 の安全性方針に従い、`disconnect()` は `Browser.close()` 等を一切呼ばない。
    保持している参照を破棄するのみで、既存ブラウザ・タブは閉じない。
    """

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._cdp_port: int | None = None
        self._cdp_endpoint: str | None = None

    @property
    def browser(self) -> Browser | None:
        return self._browser

    @property
    def cdp_port(self) -> int | None:
        return self._cdp_port

    @property
    def cdp_endpoint(self) -> str | None:
        return self._cdp_endpoint

    @property
    def is_connected(self) -> bool:
        return self._browser is not None and self._browser.is_connected()

    async def connect(self, cdp_port: int) -> Browser:
        """`cdp_port` の既存 Chrome に接続する。

        既に同じポートへ接続済みなら再利用する（多重接続しない）。
        """
        if self.is_connected and self._cdp_port == cdp_port:
            assert self._browser is not None
            return self._browser

        ws_endpoint = await self._resolve_ws_endpoint(cdp_port)

        if self._playwright is None:
            self._playwright = await async_playwright().start()

        try:
            browser = await self._playwright.chromium.connect_over_cdp(ws_endpoint)
        except Exception as exc:
            raise CdpConnectionError(
                f"CDP ({ws_endpoint}) への接続がタイムアウトしたか失敗しました。"
                f"`chrome --remote-debugging-port={cdp_port}` で起動した Chrome が"
                "動作しているか確認してください。"
                f" (詳細: {exc})"
            ) from exc

        self._browser = browser
        self._cdp_port = cdp_port
        self._cdp_endpoint = ws_endpoint
        return browser

    async def _resolve_ws_endpoint(self, cdp_port: int) -> str:
        """`/json/version` から、ブラウザ全体の CDP WebSocket エンドポイントを取得する。

        参考実装は `/json/list`（ページ単位）の先頭タブに依存していたが、
        「1 番目に見つかったタブ」に依存し不安定なため、ブラウザ全体の
        エンドポイントを使う（§5.2）。
        """
        url = f"http://localhost:{cdp_port}/json/version"
        try:
            # urllib は同期 API のため、イベントループをブロックしないよう別スレッドで実行する。
            raw = await asyncio.to_thread(self._fetch_version_json, url)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise CdpConnectionError(
                f"指定ポート {cdp_port} で CDP に接続できません。"
                f"`chrome --remote-debugging-port={cdp_port}` で Chrome を起動してから"
                "再実行してください。"
                f" (詳細: {exc})"
            ) from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CdpConnectionError(
                f"{url} のレスポンスが正しい JSON ではありません: {exc}"
            ) from exc

        ws_endpoint = data.get("webSocketDebuggerUrl")
        if not ws_endpoint:
            raise CdpConnectionError(
                f"{url} のレスポンスに webSocketDebuggerUrl が含まれていません"
            )

        return ws_endpoint

    @staticmethod
    def _fetch_version_json(url: str) -> bytes:
        """`asyncio.to_thread()` から呼び出す同期 HTTP GET。localhost 固定のローカル CDP エンドポイント。"""
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(
            request, timeout=CDP_VERSION_ENDPOINT_TIMEOUT_SECONDS
        ) as response:
            return response.read()

    async def disconnect(self) -> None:
        """§5.4: 参照を破棄するのみ。`Browser.close()` 等は絶対に呼ばない。

        要検証事項（設計ドキュメント §5.4 / §15-1）: Playwright ドライバ側の
        内部 CDP セッションが、明示的に close しないまま参照を破棄した場合に
        プロセス終了までリークしないかどうかは、実機の Chrome を使った結合テストで
        確認する必要がある。
        """
        self._browser = None
        self._cdp_port = None
        self._cdp_endpoint = None
