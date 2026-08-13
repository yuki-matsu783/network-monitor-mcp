# network-monitor-mcp-py 設計ドキュメント

## 1. 目的

Playwright/Chrome DevTools Protocol (CDP) 経由でブラウザのネットワーク通信（リクエスト／レスポンス）を観測し、LLM (Claude 等) が参照できる形で MCP ツールとして提供する。

参考実装 [`playwright-min-network-mcp`](../参考ソースコード/playwright-min-network-mcp)（TypeScript）を Python に移植するが、以下 2 点を要件として変更する。

1. **新規ブラウザを起動しない。既存の CDP 対応 Chrome（`--remote-debugging-port` 付きで起動済み）に接続する。**
   画面操作（クリック・入力・遷移など）は本ツールの責務外とし、ユーザー自身や別の MCP（例: Playwright MCP、Chrome DevTools MCP）が同じ Chrome を操作する。本ツールはその結果として発生するネットワーク通信だけを横から観測する。
2. **画面操作の結果として生じたリクエスト・レスポンスの内容を LLM に伝える。**
   スコープはネットワーク監視のみ（ページ遷移イベントやスクリーンショット等は対象外）。参考実装が持つ 5 ツール（`start_monitor` / `update_filter` / `stop_monitor` / `get_recent_requests` / `get_request_detail`）を踏襲する。

## 2. 参考実装との差分サマリ

| 項目 | 参考実装 (TS) | 本実装 (Python) |
|---|---|---|
| ブラウザ起動 | `chromium.launchServer()` で新規起動 | 起動しない。既存 Chrome（ユーザー/他ツールが起動済み）に接続するのみ |
| CDP 接続方法 | 生の `WebSocket` で CDP メッセージを手組み | Playwright `async_api` の `chromium.connect_over_cdp()` を使用 |
| リクエスト/レスポンスの紐付け | `requestId` を自前の `Map` で管理し、`Network.getResponseBody` のレスポンスを「まだ body の無い直近のリクエスト」に当てはめるヒューリスティック（並行リクエストで誤対応するリスクあり） | Playwright の `Response.request` で 1:1 に紐付く（自前のマッチングロジック不要） |
| stop 時の挙動 | `browserServer.close()` で自ら起動したブラウザ・タブごと終了 | 既存ブラウザは**閉じない**。CDP セッションを切断し、イベントリスナーを外すだけ |
| MCP SDK | `@modelcontextprotocol/sdk` (`Server` + `setRequestHandler`) | `mcp` パッケージ (`mcp.server.mcpserver.MCPServer`, `@mcp.tool()` デコレータ、FastMCP 系 API) |
| スキーマ検証 | `zod` | `pydantic` (MCPServer のツール引数として型ヒント + pydantic モデルを使用) |

## 3. 想定運用構成（画面操作用 MCP との同時起動）

本ツールは**単体では画面操作を行わない**ため、通常は以下のように**2 つの MCP サーバーを同時に起動**して使う想定である。

- **画面操作用 MCP**（例: `@playwright/mcp`、Chrome DevTools MCP 等、または人間が手動操作）: クリック・入力・ページ遷移・スクリーンショット取得などを担当。多くの場合こちら側が Chrome の起動も担う（`--remote-debugging-port` 付き、または `--cdp-endpoint` オプションで既存 Chrome に接続）。
- **network-monitor-mcp-py（本ツール）**: 画面操作の結果として発生したネットワーク通信の詳細（body 含む）をキャプチャ・保持し、LLM の求めに応じて返す。

両者は同一の CDP ポートに対して**それぞれ独立に CDP クライアント接続を張る**。CDP（Chrome DevTools Protocol）は複数クライアントからの同時接続を仕様上サポートしており（実際に DevTools を複数ウィンドウ開いても問題なく動作するのと同様）、接続自体が競合したり処理が壊れたりすることはない。

### 3.1 重複の有無の検討

ユーザーからの懸念「処理が重複していないか」について、明示的に整理する。

| 処理 | 担当 | 本ツールが行うか |
|---|---|---|
| Chrome の起動 | 画面操作用 MCP、またはユーザーが手動 | ❌ 行わない（§5.4 でも明記） |
| クリック・入力・ページ遷移・スクリーンショット | 画面操作用 MCP | ❌ 行わない（§11 でスコープ外と明記） |
| CDP への接続（`Network.enable` 相当） | 両方がそれぞれ独立に実施 | ✅ 行うが、軽量なイベント購読の二重化であり実害のあるコスト重複ではない |
| リクエスト/レスポンス body の取得・保持・フィルタ・UUID 検索 | 本ツールのみ | ✅ 本ツール固有の付加価値。他方には無い機能 |

`@playwright/mcp` 等の画面操作用 MCP は、多くの場合「直近のナビゲーション以降に発生したリクエスト一覧（URL・method・status 程度）」を返す簡易な機能を併せ持つが、レスポンス body の保持・content-type/URL/method によるフィルタリング・複数ナビゲーションをまたいだ永続バッファ・UUID による詳細取得は持たない。したがって本ツールは「同じ情報を二重に取得する」のではなく、**浅い一覧（画面操作用 MCP）と深い詳細キャプチャ（本ツール）の補完関係**にある。この位置付けは参考実装の `CLAUDE.md` が "in collaboration with Playwright MCP" と表現している点とも一致する。

## 4. 全体アーキテクチャ

```mermaid
flowchart LR
    subgraph external["ユーザー環境（別プロセス）"]
        chrome["Chrome\n--remote-debugging-port=9222\n(ユーザー or 他ツールが起動)"]
        driver["画面操作を行う何か\n(人間 / Playwright MCP / Chrome DevTools MCP)"]
    end

    subgraph mcp["network-monitor-mcp-py (本リポジトリ)"]
        server["MCPServer\n(stdio)"]
        cdpclient["CdpClient\nchromium.connect_over_cdp()"]
        monitor["NetworkMonitor\nfilter + buffer"]
        server --> monitor
        monitor --> cdpclient
    end

    llm["LLM (Claude 等)"]

    driver -- "クリック/入力/遷移" --> chrome
    cdpclient -- "CDP接続 (同一ポート)" --> chrome
    chrome -- "request/response events" --> monitor
    llm -- "MCP tool call (stdio)" --> server
    server -- "JSON (request/response 要約)" --> llm
```

- 本ツールと画面操作を行うツールは**同じ Chrome の同じ CDP ポート**に別々に接続する（CDP は複数クライアントからの接続を許容する）。
- 本ツールはブラウザのライフサイクル（起動・終了）に一切関与しない。

## 5. 接続方式の設計判断

### 5.1 なぜ Playwright API 経由か（生 CDP WebSocket ではなく）

参考実装は `Network.enable` を手動で送信し、`Network.requestWillBeSent` / `Network.responseReceived` / `Network.getResponseBody` を自前でパースしている。特に `Network.getResponseBody` のレスポンスには `requestId` が含まれない（CDP 仕様上、リクエスト時に発行した `id` でしか紐付けられない）ため、参考実装は「まだ body の無い直近のリクエストに body を当てる」というヒューリスティックでごまかしている。同時に複数のリクエストが飛ぶ画面では誤ったリクエストに body が付く可能性がある。

Python では Playwright の `async_api` が `BrowserContext.on("request"/"response")` イベントを提供し、`Response.request` で発生元リクエストと 1:1 に紐付く。`response.body()` / `response.text()` も CDP の `Network.getResponseBody` を内部で正しく呼び出す。これにより自前のマッチングロジックが不要になり、実装量・バグ両面で有利なため採用する。

CDP プロトコルへの依存自体は `connect_over_cdp()` の内部実装として残るため、「CDP 経由で接続する」という要件は満たしたまま実装を単純化できる。

### 5.2 既存ブラウザへの接続手順

1. `http://localhost:{cdp_port}/json/version` にアクセスし、`webSocketDebuggerUrl`（ブラウザ全体の WS エンドポイント）を取得する。
   - 参考実装は `/json/list`（ページ単位のエンドポイント一覧）から `pages[0]` を使っていたが、これは「1 番目に見つかったタブ」に依存し不安定。ブラウザ全体のエンドポイントを使う方が Playwright の流儀に合う。
2. `await playwright.chromium.connect_over_cdp(ws_endpoint)` で `Browser` を取得する。
3. `browser.contexts` を走査し、各 `BrowserContext` に `on("request")` / `on("response")` リスナーを登録する。
   - 既存 Chrome を素の `--remote-debugging-port` で起動した場合、通常 `default context` が 1 つだけ存在する。
   - `browser.contexts` が空の場合（タブが 1 つも開いていない場合）はエラーを返し、「Chrome でタブを 1 つ以上開いてから再実行してください」という趣旨のメッセージを返す。
4. 新規タブ（同一コンテキスト内）で発生したリクエストもコンテキストレベルのリスナーで自動的に捕捉される。新規ウィンドウ（別コンテキスト）が実行中に増えるケースは初期実装ではスコープ外とする（§11 に将来課題として記載）。

### 5.3 接続失敗時のエラーハンドリング

- `/json/version` への接続に失敗した場合（Chrome が起動していない、ポートが違う等）: 「指定ポートで CDP に接続できません。`chrome --remote-debugging-port={port}` で Chrome を起動してから実行してください」という具体的な復旧手順を含むエラーメッセージを返す。
- `connect_over_cdp()` がタイムアウトした場合も同様に分かりやすいメッセージに変換する。
- いずれも MCP の `CallToolResult` としてエラーを返す（例外を投げっぱなしにしない）。

### 5.4 stop_monitor における安全性

既存ブラウザはユーザーが実際に使っているセッションである可能性が高い。したがって `stop_monitor` は **絶対に** `browser.close()` / `context.close()` / `page.close()` を呼ばない。行うのは以下のみ：

- 登録したイベントリスナー（`context.remove_listener(...)`）の解除
- `connect_over_cdp()` で得たクライアント側の `Browser` オブジェクトへの参照を破棄（Playwright ドライバ側の内部 CDP セッション切断は Playwright に委譲する）

> **要検証事項**: Playwright Python で `connect_over_cdp()` により得た `Browser` オブジェクトに対して何も明示的に close しない場合の挙動（コネクションがプロセス終了までぶら下がらないか、MCP サーバー終了時にリークしないか）を実装時に確認する。必要であれば「リスナー解除のみ行い、`Browser` オブジェクト自体はプロセス終了まで保持し続ける」設計にする。

## 6. ディレクトリ構成

```
src/network_monitor_mcp/
├── __init__.py      # main() エントリポイント。MCPServer 生成・全ツール登録・stdio 起動
├── models.py         # pydantic モデル（参考実装の types.ts 相当）
├── config.py          # settings.json の探索・読み込み（§7.1）。exe/python 実行の判定はここに集約
├── cdp.py             # 既存 Chrome への接続・エンドポイント解決（参考実装の browser.ts 相当。「起動」ではなく「接続」のみ）
├── monitor.py         # フィルタ判定・イベントリスナー登録・バッファ管理（参考実装の monitor.ts 相当）
└── server.py          # NetworkMonitorMCP クラス。5 ツールの実装本体（参考実装の index.ts 相当）
```

`main()` は `server.py` の `NetworkMonitorMCP` インスタンスを作り `mcp.run("stdio")` を呼ぶだけの薄いエントリポイントとする。

> **既知の不整合**: 現状の `pyproject.toml` の `[project.scripts]` は `network-monitor-mcp-py = "network_monitor_mcp_py:main"` となっているが、実パッケージ名は `network_monitor_mcp`（アンダースコア区切り、`py` 無し）。実装時にエントリポイントを `network_monitor_mcp:main` に修正する。

## 7. データモデル (`models.py`)

参考実装の `types.ts` を pydantic に置き換える。

```python
class FilterConfig(BaseModel):
    content_types: list[str] | Literal["all"] = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "text/plain",
    ]
    url_include_patterns: list[str] | Literal["all"] = "all"
    methods: list[str] | None = None

class StartMonitorOptions(BaseModel):
    max_buffer_size: int = Field(default=30, le=50)
    cdp_port: int = 9222
    filter: FilterConfig = FilterConfig()

class ResponseInfo(BaseModel):
    status: int
    headers: dict[str, str] | None = None
    mime_type: str
    body: str | None = None

class NetworkRequest(BaseModel):
    uuid: str                       # uuid4、外部参照キー
    url: str
    method: str
    headers: dict[str, str] | None = None
    timestamp: float
    body: str | None = None
    response: ResponseInfo | None = None
    response_timestamp: float | None = None

class CompactNetworkRequest(BaseModel):
    uuid: str
    method: str
    url: str
    timestamp: float
    status: int | None = None
    mime_type: str | None = None
    response_timestamp: float | None = None
    request_body_preview: str | None = None
    request_body_size: int | None = None
    response_body_preview: str | None = None
    response_body_size: int | None = None
```

`uuid` は Python 標準の `uuid.uuid4()` を使用（参考実装の `randomUUID()` と同等）。

### 7.1 設定ファイルによるデフォルト値の上書き（ビルド後の再設定）

`filter`（および `cdp_port` / `max_buffer_size`）の既定値は、コードを直さず・再ビルドせずに外部 JSON ファイルで上書きできるようにする。ツール呼び出し時に明示的な引数を渡す方式（LLM が都度指定）に加えて、**サーバー起動時に読み込む静的な既定値**をユーザー側で設定できる 2 段構えにする。

**デフォルト値の解決優先順位**（上ほど優先）

1. MCP ツール呼び出し時に明示的に渡された引数（例: LLM が `start_monitor` で `filter` を指定した場合）
2. 設定ファイル（JSON）に書かれた値
3. コード内蔵の組み込みデフォルト（現行の pydantic モデルの default。§7 参照）

**設定ファイルの探索順**

配布形態（exe化 / Python 実行）によって「どこを見るか」を自動判定する。ユーザーがファイルを一切用意しなくても動くよう、見つからない場合は組み込みデフォルトにフォールバックする。

1. 環境変数 `NETWORK_MONITOR_MCP_CONFIG` で明示的にパスが指定されていれば最優先（`.mcp.json` の `env` フィールドで渡せる。テストや、実行ファイルと違う場所に置きたい場合の逃げ道として残す）
2. 自動検出（`settings.json` という固定ファイル名で探す）
   - **exe 化されている場合**（PyInstaller で `--onefile` 等でビルドした exe から起動された場合）: **exe 本体と同じディレクトリ**の `settings.json`
   - **Python から直接実行している場合**（`uv run` や `python -m` などで dev 環境から起動した場合）: **エントリポイントとして実行された main スクリプトと同じディレクトリ**の `settings.json`
3. どちらも見つからなければ組み込みデフォルトのみを使用（エラーにしない）

**判定方法（実装イメージ）**

```python
import sys
from pathlib import Path

def resolve_settings_dir() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller が生成した exe から起動された場合、
        # sys.executable は exe 自身のパスになる
        return Path(sys.executable).resolve().parent

    # 通常の python 実行: エントリポイントの __main__ モジュールの
    # __file__ が置かれているディレクトリを "main スクリプトの場所" とみなす
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file:
        return Path(main_file).resolve().parent

    # __file__ が取れない特殊な起動のされ方（対話モード等）のみ cwd にフォールバック
    return Path.cwd()
```

> **既知の留意点**: `network-monitor-mcp-py`（console_scripts 経由でインストールした場合）で起動すると、`__main__.__file__` は `.venv/bin/network-monitor-mcp-py`（Windows では `Scripts\network-monitor-mcp-py.exe` ではなく生成された起動用スクリプト）になる。「プロジェクトルート」ではなく「その起動スクリプトの場所」が探索先になる点に注意。プロジェクトごとに設定を変えたい dev 用途では、環境変数 `NETWORK_MONITOR_MCP_CONFIG` での明示指定を推奨する。exe 配布時（主要ユースケース）はこの曖昧さがなく、exe と `settings.json` を同じフォルダに置くだけで確実に機能する。

**ファイル形式の例**

```json
{
  "cdp_port": 9222,
  "max_buffer_size": 30,
  "filter": {
    "content_types": ["application/json", "text/css"],
    "url_include_patterns": ["api/", "/graphql"],
    "methods": ["GET", "POST"]
  }
}
```

**実装方針**

- `resolve_settings_dir()`（`config.py` に配置）と `settings.json` 読み込みは `main()` 起動時に一度だけ実行し、`FilterConfig` / `StartMonitorOptions` の Python 側デフォルトとして差し込む。`sys.frozen` は PyInstaller が exe 実行時に自動でセットする標準的な慣習であり、追加の依存ライブラリは不要（標準ライブラリの `sys` / `pathlib` / `json` + 既存の pydantic モデルの `model_validate` で完結）。
- ファイルが存在するがスキーマ違反（例: `content_types` が文字列配列でない）の場合は、**黙って無視せず**起動時にエラーとして落とす（誤設定に気付けないまま監視が想定と違う挙動になるのを防ぐため）。
- ファイルが存在しない場合は組み込みデフォルトにフォールバックし、エラーにはしない（exe 配布時、`settings.json` を置かなくても動くようにするため）。

**制約（ホットリロードはしない）**

設定ファイルが読まれるのは MCP サーバー**プロセス起動時**のみ。稼働中のプロセスに対してファイルを書き換えても自動反映はされない（`.mcp.json` からサーバーを再起動すれば反映される）。稼働中に既定値を変えたい場合は、これまで通り `update_filter` ツールをその場で呼び出す運用とする。この制約は初期実装のスコープとし、ファイル変更の監視（watch）による動的リロードは §11 の将来課題に含める。

## 8. 提供ツール仕様

参考実装と同一の 5 ツールを提供する。入出力仕様（デフォルト値含む）は参考実装を踏襲し、Python 側での変更点のみ明記する。

### 8.1 `start_monitor`
- 引数: `max_buffer_size`（既定 30, 上限 50）, `cdp_port`（既定 9222）, `filter`（`content_types` / `url_include_patterns` / `methods`）
  - いずれの引数も省略時は §7.1 で解決された既定値（設定ファイル > 組み込みデフォルト）が使われる。
- 動作:
  1. 既に接続済みなら再利用（多重接続しない。参考実装が `browserServer` の有無で判定していたのと同様に、`Browser` 接続済みかどうかで判定）
  2. `cdp.connect(cdp_port)` で既存 Chrome に接続
  3. `monitor.start(context, filter, max_buffer_size)` でリスナー登録
- 戻り値: `MonitorStatus`（`status: "started"`, `buffer_size`, `filter`, `cdp_endpoint`, `cdp_port`）

### 8.2 `update_filter`
- 引数: `filter` のみ（必須）
- 動作: 監視中でなければエラー。バッファをクリアし、フィルタ設定を差し替える。
  - 参考実装は WebSocket を張り直していたが、本実装ではリスナーは既存のまま、リスナーが参照するフィルタ設定オブジェクトを更新するだけでよい（§2 差分参照）。再接続不要。
  - **注意**: バッファをクリアするのは本ツールが保持する詳細キャプチャ用バッファのみであり、画面操作用 MCP 側の状態には一切影響しない（§3 参照）。

### 8.3 `stop_monitor`
- 引数なし
- 動作: §5.4 の安全性方針に従い、リスナー解除のみ。ブラウザ・タブは一切閉じない（画面操作用 MCP 側のセッションにも影響しない）。

### 8.4 `get_recent_requests`
- 引数: `count`（既定 10）, `include_headers`（既定 false）
- 動作: バッファを timestamp 降順ソートし先頭 `count` 件を `CompactNetworkRequest` に変換して返す。body は 512 バイトのプレビュー + 全体サイズを付与。

### 8.5 `get_request_detail`
- 引数: `uuid`（必須、UUID v4 形式）, `include_headers`（既定 false）
- 動作: バッファから該当 `uuid` を検索。見つからなければ `error` フィールドを含む JSON を返す（例外にしない）。body は 50KB を超える場合切り詰め、末尾に `... [truncated from N bytes]` を付与。

## 9. フィルタリング仕様

参考実装 `monitor.ts` のロジックをそのまま踏襲する。

- **リクエスト段階のフィルタ**（`request` イベント時に判定。早期に弾いて無駄なイベント処理を避ける）
  - `url_include_patterns`: `"all"` なら無条件通過。配列の場合は各要素を正規表現として `url` に対しテストし、1 つでもマッチすれば通過。不正な正規表現は警告ログを出しスキップ。
  - `methods`: 指定があればそのメソッドのみ通過。
- **レスポンス段階のフィルタ**（`response` イベント時に判定。Content-Type はレスポンスでしか分からないため）
  - `content_types`: `"all"` なら無条件通過。`[]` なら常に除外。配列の場合は `mime_type` に対して部分一致（`in` 判定）。
- フィルタを通過したリクエストのみ FIFO バッファ（`collections.deque(maxlen=max_buffer_size)`）に追加し、そのタイミングで初めて `response.body()` を取得する（除外されたものは body 取得コストをかけない。参考実装と同じ最適化方針）。

## 10. 並行処理・状態管理

- Playwright `async_api` はイベントループ上で動作するため、MCP サーバーも `anyio`（`mcp.run("stdio")` 内部で使用）の非同期ランタイム上で一貫して動かす。
- リスナーコールバック（`on("response")` 内で `await response.text()` する処理）と MCP ツールハンドラ（`get_recent_requests` 等でバッファを読む処理）が同一イベントループ上で協調動作するため、参考実装のような明示ロックは不要（Python の asyncio はシングルスレッドで、`await` を跨がない限りバッファ操作はアトミック）。ただし `deque` への追加とツールからの読み取りの間で `await` を挟まないよう実装上注意する。
- レスポンス body の取得（`await response.text()`）は失敗しうる（例: リダイレクトで body が取得できない、バイナリで decode 不可 等）ため `try/except` で握りつぶし、`body=None` のまま buffer には残す（監視自体は継続する）。

## 11. スコープ外（将来課題）

ユーザー確認の結果、今回のスコープは**ネットワーク監視のみ**とし、以下は対象外とする（必要になれば別途設計する）。

- ページ遷移・URL 変化・console.log/error などの「画面イベント」の収集
- スクリーンショット・DOM スナップショット取得ツール
- ~~実行中に増える新規 `BrowserContext`（別ウィンドウ）への追従~~ → v2 でスコープに取り込む（§16.5）
- 設定ファイル（§7.1）の変更監視によるプロセス無停止でのホットリロード（初期実装は起動時読み込みのみ）

> v1 の将来課題のうち「新規 `BrowserContext` 追従」は §16 の機能拡充設計で対応する。それ以外（画面イベント収集、スクリーンショット、ホットリロード、リクエストのモック・書き換え）は v2 でも引き続きスコープ外（§16.13）。

## 12. 技術スタック

- `mcp>=2.0.0`: `mcp.server.mcpserver.MCPServer`（`@mcp.tool()` デコレータ + `mcp.run("stdio")`）
- `playwright>=1.62.0`: `async_api`, `chromium.connect_over_cdp()`
- 引数バリデーション: pydantic モデル（`mcp.tool()` は型ヒントから自動でスキーマ生成するため、素の dataclass/BaseModel を引数型として使う）
- HTTP（`/json/version` 取得用）: 標準ライブラリ `urllib.request` もしくは `httpx`（Playwright が依存に含む `pytest-cov` ではなく、既存の依存に `httpx` があれば流用。無ければ標準ライブラリで十分なので追加依存は増やさない方針）

## 13. テスト方針

参考実装の `CLAUDE.md` に準拠しつつ Python 流に翻訳する。

- ユニットテスト（`tests/unit/`）: フィルタ判定関数（`monitor.py` の `should_include_*`）、body 切り詰めロジック、pydantic モデルのデフォルト値を、Playwright/CDP をモックして高速に検証。
- 結合テスト（`tests/integration/`、任意・CI では skip 可）: 実際に Chrome を `--remote-debugging-port` 付きで起動し、`connect_over_cdp` → 実ページ遷移 → `get_recent_requests` の一連の流れを検証。
- `pytest-asyncio` を使用（既に dev dependency に存在）。

## 14. 利用例（`.mcp.json`）

```json
{
  "mcpServers": {
    "network-monitor": {
      "command": "network-monitor-mcp-py",
      "env": {
        "NETWORK_MONITOR_MCP_CONFIG": "/path/to/project/network-monitor.settings.json"
      }
    }
  }
}
```

`env.NETWORK_MONITOR_MCP_CONFIG` は任意。指定すればそのプロジェクト専用の既定フィルタ（§7.1）を、再ビルド・コード変更なしに `.mcp.json` と設定ファイルの編集だけで切り替えられる。

前提として Chrome を別途 `--remote-debugging-port=9222` 付きで起動しておく（または画面操作を担当する別 MCP がその起動を担う）。

```
1. （前提）chrome --remote-debugging-port=9222 で Chrome 起動、または操作用 MCP が起動
2. start_monitor                                     # 既定: JSON/フォームデータのみ
3. [Playwright MCP 等で画面操作]
4. get_recent_requests
5. get_request_detail --uuid=...
6. stop_monitor                                      # ブラウザは終了しない
```

## 15. オープン事項（実装前に決めきれていない点）

1. §5.4 の「`Browser` オブジェクトを close せず保持し続けた場合のリソースリーク有無」は実装時に Playwright の挙動を確認して確定する。
2. `pyproject.toml` のエントリポイント不整合の修正（§6 既知の不整合）。
3. `httpx` を新規依存に追加するか、標準ライブラリで済ませるかは実装時に確定（現時点では標準ライブラリ方針で進める）。

## 16. 機能拡充設計（v2）

v1 リリース後のフィードバックで採用が決まった 10 項目を対象とする。既存の設計方針――**観測専用**（§1）、**ブラウザのライフサイクルに一切関与しない**（§5.4）――はここでも維持し、すべての新機能はこの制約の内側で設計する。

### 16.0 対象一覧

| # | 項目 | 分類 |
|---|---|---|
| 16.2 | 失敗リクエストの可視化 | 監視対象拡張 |
| 16.3 | WebSocket 監視 | 監視対象拡張 |
| 16.4 | タイミング情報の付加 | 監視対象拡張 |
| 16.5 | 複数タブ／新規ウィンドウ追従 | 監視対象拡張 |
| 16.6 | 統計サマリツール `get_summary` | 出力・検索性 |
| 16.7 | 本文/URL 全文検索ツール `search_requests` | 出力・検索性 |
| 16.8 | ステータスコードフィルタ | 出力・検索性 |
| 16.9 | HAR エクスポート `export_har` | 出力・検索性 |
| 16.10 | 機密情報の自動マスキング | 安全性・運用性 |
| 16.11 | バッファのファイル永続化（JSONL） | 安全性・運用性 |

### 16.1 データモデルの追加・変更（`models.py`）

```python
class TimingInfo(BaseModel):
    """Playwright `Request.timing`（CDP ResourceTiming 相当）をそのまま写した、各フェーズの
    所要時間（ミリ秒、リクエスト開始からの相対値）。取得できない値は -1 のまま保持する
    （Playwright の仕様に合わせ、0 に丸めない）。"""
    start_time: float
    domain_lookup_start: float
    domain_lookup_end: float
    connect_start: float
    connect_end: float
    secure_connection_start: float
    request_start: float
    response_start: float
    response_end: float


class FailureInfo(BaseModel):
    """`requestfailed` イベントで得られる失敗理由（§16.2）。"""
    error_text: str
    timestamp: float


class WebSocketFrame(BaseModel):
    """WebSocket の 1 フレーム（送受信）（§16.3）。"""
    uuid: str
    connection_url: str          # WebSocket 接続先 URL（ws:// / wss://）
    direction: Literal["sent", "received"]
    timestamp: float
    payload: str
    opcode: Literal["text", "binary"]


class NetworkRequest(BaseModel):
    ...  # 既存フィールド（§7）はそのまま維持し、以下を追加
    timing: TimingInfo | None = None
    failure: FailureInfo | None = None
```

`response` と `failure` は排他（通信が `response` イベントに到達したものは `failure=None`、`requestfailed` に到達したものは `response=None`）。バッファに入る時点でどちらか一方は必ず埋まっているため、参照側は「両方 None」のケースを気にしなくてよい。

`CompactNetworkRequest` には `failure_text: str | None` を追加する。`MonitorStatus`（§7）には `redact_enabled: bool` を追加し、現在のセッションレベルのマスク設定（§16.10.1）を `start_monitor` / `update_filter` の戻り値から確認できるようにする。

### 16.2 失敗リクエストの可視化

現行の `on_request_failed`（[monitor.py:172-175](../src/network_monitor_mcp/monitor.py#L172-L175)）は `_pending` から削除するだけで、CORS ブロックや DNS 失敗、中断されたリクエストは LLM から一切見えない。「API が呼ばれているはずなのに結果が見えない」という調査で詰まる原因になるため、可視化する。

- リクエスト段階のフィルタ（URL/method）を通過していたものに限り、`failure` 付きの `NetworkRequest`（`response=None`）としてそのままバッファに追加する。
- content_type フィルタは response が存在しないため適用しない（判定材料がないので通過扱いにする）。
- `FilterConfig.include_failed_requests: bool = True` を追加。ノイズが多い環境では明示的にオフにできるようにする。

### 16.3 WebSocket 監視

Playwright は `"request"` / `"response"` に加え `"websocket"` イベントを発火するが、これは `BrowserContext` ではなく **`Page`** に生えている（実装時に Playwright Python の型スタブを確認して確定。当初案の `context.on("websocket")` は誤りだったため修正した）。得られる `WebSocket` オブジェクトが `"framesent"` / `"framereceived"` イベント（payload は text フレームなら `str`、binary フレームなら `bytes`）を持つ。これらを購読し `WebSocketFrame`（§16.1）として専用バッファに貯める。binary フレームは非可逆デコードで内容を破壊しないよう `<binary frame: N bytes>` というプレースホルダに変換し、`opcode="binary"` を付与する。

- 新規ツール `get_recent_websocket_messages(count: int = 10, connection_url_pattern: str | None = None, redact: bool = True)` を追加する。HTTP とはライフサイクル・データ形状が異なりすぎるため、既存の `get_recent_requests` には混ぜず別系統のツールにする。`redact` は §16.10.1 の呼び出しレベル制御（payload が JSON の場合のみ body フィールド名でのマスキング対象になる。フレームに HTTP ヘッダは無いためヘッダマスクは適用外）。
- フィルタに `FilterConfig.websocket_url_patterns: list[str] | Literal["all"] = "all"` を追加（`url_include_patterns` と同様、正規表現を `connection_url` に対して判定）。
- WebSocket は 1 接続で大量のフレームが流れうるため、HTTP 用の `max_buffer_size` とは独立に `max_ws_buffer_size`（既定 100、上限 500、`StartMonitorOptions.max_ws_buffer_size` で設定可能）を設ける。
- `Page` は既存タブ（`context.pages`）走査と、新規タブ捕捉用の `context.on("page", ...)` の両方から attach する（§16.5 の新規 `BrowserContext` にも同じ処理を適用する）。

§16.14-2 は実装時に解決済み: Playwright Python の型スタブ上、`page.on("websocket")` は CDP 接続経由でも新規起動ブラウザ経由でも同じ `Page` インターフェースを介するため、挙動に差は生じない（ユニットテストはフェイクオブジェクトによる配線検証、実 Chrome での最終確認は結合テストで別途行う）。

### 16.4 タイミング情報の付加

`on_response` 内で `request.timing`（`ResourceTiming` 相当の dict）を取得し `TimingInfo` に変換して `pending.timing` に格納する。§16.6 の「遅いリクエスト Top N」は `timing.response_end - timing.start_time` を使う。

> 要検証（§16.14-3）: `request.timing` の全フィールドが `on_response` の時点で確定しているか（`responseEnd` は response 受信直後で埋まらない可能性がある）。

### 16.5 複数タブ／新規ウィンドウ追従

現行の `NetworkMonitor.start()`（[monitor.py:112](../src/network_monitor_mcp/monitor.py#L112)）は `start_monitor` が固定的に選ぶ `browser.contexts[0]` にのみリスナーを張る（§8.1, [server.py:126](../src/network_monitor_mcp/server.py#L126)）。同一 `context` 内の新規タブは既にコンテキストレベルのリスナーで自動捕捉されるが（§5.2-4）、別ウィンドウ（別 `BrowserContext`）は捕捉できない。v2 では以下の方針にする。

1. `start_monitor` 実行時、`browser.contexts` **全件** にリスナーを登録する（1 件目固定をやめる）。`NetworkMonitor` は単一 `context` ではなく `context` の集合（`_context_handlers: dict[BrowserContext, dict[str, Callable]]`）を保持するよう変更する。
2. 新規 `BrowserContext` の検知は `Browser.on("context", ...)` イベントで行う。Playwright Python の型スタブ上に "Emitted when a new browser context is created." と明記された公開イベントとして存在することを実装時に確認できたため（§16.14-1 は解決）、ポーリングは採用しない。
3. 消滅した `BrowserContext`（ユーザーがウィンドウを閉じた場合）は `context.on("close", ...)` で検知し、リスナー参照を破棄するのみで、`context.close()` は呼ばない（§5.4 の安全性方針を踏襲）。close 済み `context`/`page` に対する `remove_listener()` が失敗しても監視の停止処理自体は継続させ、警告ログのみ出す（§10 の「監視継続を優先する」方針に準ずる）。

### 16.6 統計サマリツール `get_summary`

引数: `redact: bool = True`（§16.10.1）。既存バッファに対する集計のみで、新規イベント購読は不要。

```python
{
  "total_captured": int,
  "by_status_class": {"2xx": int, "3xx": int, "4xx": int, "5xx": int, "failed": int},
  "error_rate": float,                              # (4xx+5xx+failed) / total_captured
  "slowest": [CompactNetworkRequest, ...],          # timing 基準の降順、最大5件（body プレビューは redact に従う）
  "recent_failures": [CompactNetworkRequest, ...],  # failure を持つもの最大5件
  "time_range": {"first": float, "last": float},
}
```

バッファが大きくなった際、`get_recent_requests` を何度も呼ばせるより低コストで全体像を掴めるようにする狙い。

### 16.7 全文検索ツール `search_requests`

```python
async def search_requests(
    query: str,
    fields: list[Literal["url", "request_body", "response_body"]] = ["url", "request_body", "response_body"],
    regex: bool = False,
    count: int = 10,
    redact: bool = True,
) -> dict: ...
```

- `regex=False`（既定）は大小無視の部分一致、`regex=True` は `re.search`。不正な正規表現は `ToolError`。
- ヒットした `CompactNetworkRequest` に `matched_field` と、ヒット箇所前後 100 文字程度の `snippet` を付与して返す。
- 検索は `apply_redaction`（§16.10.2）適用後の文字列に対して行う。`effective_redact=True`（セッション・呼び出し両レベルとも有効）の場合、マスクされた値の中身は検索でも取得できない（「マスクされている」という事実にはヒットしうるが、元の値には到達できない）。`redact=False` を明示すれば生の値を対象に検索できる。

### 16.8 ステータスコードフィルタ

`FilterConfig.status_codes: list[int] | None = None` を追加する。既存の `should_include_by_content_type`（[monitor.py:48](../src/network_monitor_mcp/monitor.py#L48)）と同じ response 段階のタイミングで判定する `should_include_by_status` を新設し、両方を通過したものだけバッファに入れる。`None`（既定）は無制限で、既存動作と完全に後方互換。

### 16.9 HAR エクスポート `export_har`

```python
async def export_har(
    path: str | None = None,   # None ならファイルに書かず HAR JSON を文字列で返す
    redact: bool = True,       # §16.10.1: このレスポンス（または書き出すファイル）にのみ適用
) -> dict:                     # {"format": "har", "entry_count": int, "path": str | None, "har": dict | None}
    ...
```

- バッファ内の `NetworkRequest` を [HAR 1.2](http://www.softwareishard.com/blog/har-12-spec/) の `log.entries[]` に変換する（`startedDateTime`, `time`, `request`, `response`, `timings`）。
- `timing`（§16.4）があれば HAR の `timings` にマッピングし、無ければ HAR 仕様上「計測不可」を表す `-1` を使う。
- `path` 未指定時は HAR JSON をそのまま返すが、バッファが大きいとレスポンスも大きくなるため、tool description で `path` 指定（ファイル書き出し）を推奨する旨を明記する。
- WebSocket フレーム（§16.3）は HAR 1.2 の標準スキーマで表現できないため対象外とする（非標準の `_webSocketMessages` 拡張は仕様外なので出さない。将来 HAR 1.3 策定を待つ）。

### 16.10 機密情報の自動マスキング（既定 ON、二段階でオフ可能）

現行実装は `headers` / `body` を（`include_headers` による制御はあるものの）ほぼ生のまま LLM に返す。`Authorization` ヘッダや `Set-Cookie`、JSON body 中の `password` / `token` がそのまま会話コンテキストに乗り得るのは、observe-only ツールとして見落とされやすい安全性のギャップである。v2 では**既定でマスクする**方針に変更する。

```python
class RedactionConfig(BaseModel):
    enabled: bool = True
    header_names: list[str] = [
        "authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key",
    ]
    body_field_names: list[str] = [
        "password", "token", "access_token", "refresh_token", "secret", "api_key",
        "authorization", "client_secret",
    ]
    mask: str = "***REDACTED***"
```

- ヘッダ名は大小無視で完全一致、body フィールド名は JSON としてパースできた場合のみキー名で完全一致判定する（バイナリ／`multipart/form-data` など JSON でない body まではマスキングを頑張らない。§16.14-4 の既知の制約）。
- `include_headers=True` はヘッダそのものを含めるかどうかの制御であり、マスクする/しないとは独立した軸として扱う（値を出す場合でもマスク要否は下記の二段階判定に従う）。

#### 16.10.1 二段階の ON/OFF（セッションレベル × 呼び出しレベル）

マスクの有効・無効は次の 2 箇所で指定でき、**どちらか一方でも「無効化」が指定されていればマスクしない**（AND 合成＝無効化は OR）。

| レベル | 指定方法 | 既定値 | 反映範囲 |
|---|---|---|---|
| セッションレベル（MCP サーバ起動時） | `StartMonitorOptions.redact.enabled`。settings.json（§7.1）の既定値、または `start_monitor` 引数で上書き | `True` | 監視セッション全体（`stop_monitor` されるまで）。§16.11 の永続化にも適用される |
| 呼び出しレベル（ツール利用時） | 参照系ツール（下記）の引数 `redact: bool = True` | `True` | そのツール呼び出し 1 回のレスポンスのみ |

```python
effective_redact = session.redact.enabled and call.redact
```

`redact` 引数を追加するツール: `get_recent_requests` / `get_request_detail` / `get_recent_websocket_messages` / `get_summary` / `search_requests` / `export_har`。いずれも既定値 `True`（＝マスクする）で、呼び出し時に `redact=False` を渡すとそのレスポンスに限りマスクを無効化できる。

#### 16.10.2 適用タイミング（読み取り時）

`RedactionConfig` を呼び出しごとに変えられるようにするため、v1 素案（バッファ格納時にマスクして平文を残さない案）から変更し、**バッファには常に生の値を保持し、各ツールがレスポンスを組み立てる直前に `apply_redaction(request, effective_redact)` を適用する**方式にする。

- ヘルパー関数 `apply_redaction(request: NetworkRequest, mask: bool, config: RedactionConfig) -> NetworkRequest` を新設し、`mask=True` のときだけ該当ヘッダ/body フィールドを `"***REDACTED*** (N chars)"`（値の長さのみ残す）に置き換えたコピーを返す。`mask=False` はそのまま複製を返す。
- §16.7 `search_requests` は `apply_redaction` 適用後の文字列に対して検索する（`effective_redact=True` の呼び出しでは、マスクされた値の中身は検索でも取得できない）。
- §16.9 `export_har` / §16.11 の永続化も同じヘルパーを使うが、**永続化（JSONL 追記）はセッションレベルの `redact.enabled` のみを使う**（§16.11 参照。呼び出しレベルの `redact` はその場のレスポンスにしか影響しない）。

#### 16.10.3 注意（信頼境界としての限界）

呼び出しレベルの `redact=False` は、ツール呼び出しを発行する主体（多くの場合 LLM 自身）が指定できるため、セッションレベルで `enabled=True` にしていても、個々の呼び出しで容易に無効化できてしまう。これは今回の要件（どちらか一方の無効化で足りる）どおりの仕様であり、**「LLM に対して機密情報を絶対に見せない」ことを機械的に強制する仕組みではなく、既定で漏らさないためのセーフガード**という位置付けである点を利用者側で認識しておく必要がある（本当に強制したい場合は `header_names` / `body_field_names` に対応するフィールド自体を監視対象から外す、あるいは §16.13 で対象外としているモック/インターセプト方式で当該ヘッダを送らせない、といった別の手段が必要）。

### 16.11 バッファのファイル永続化（JSONL）

`StartMonitorOptions.persist_path: str | None = None` を追加する。指定時、バッファへの追加と同じタイミングで同一レコードを JSON Lines として追記書き込みする（`asyncio.to_thread` でブロッキング I/O をイベントループから逃がす。§10 の協調動作方針を踏襲）。

- 書き込み時のマスク要否は**セッションレベルの `redact.enabled`（§16.10.1）のみ**で判定する（永続化はイベント駆動でありツール呼び出しのコンテキストを持たないため、呼び出しレベルの `redact` 引数は影響しない）。`redact.enabled=True`（既定）ならマスク済みレコードのみを書き込み、生の秘密情報はディスクに残さない。`redact.enabled=False` を明示したセッションでは、生のレコードがそのまま書き込まれる点に注意する。
- 追記のみで削除・ローテーションはしない（v2 スコープ外。必要なら運用側で外部ログローテートツールに任せる）。
- `stop_monitor` 時にファイルハンドルをクローズする。
- メモリ上のバッファ（`max_buffer_size` 件のリングバッファ）とは独立した「全件アーカイブ」という位置付け。`get_recent_requests` 等の参照系ツールは引き続きメモリバッファのみを見る（ファイルは事後解析・他ツールでの参照用であり、本 MCP 自身が読み返すことはしない）。

### 16.12 ツール一覧（v2 更新後）

| ツール | 状態 | 概要 |
|---|---|---|
| `start_monitor` | 変更 | 全 `BrowserContext` を対象化（§16.5）、`persist_path` / `redact`（セッションレベル、§16.10.1）オプション追加 |
| `update_filter` | 変更 | `status_codes` / `websocket_url_patterns` / `include_failed_requests` 追加 |
| `stop_monitor` | 変更 | 永続化ファイルのクローズを追加 |
| `get_recent_requests` | 変更 | `failure_text` を含むよう拡張。引数 `redact: bool = True`（呼び出しレベル、§16.10.1）追加 |
| `get_request_detail` | 変更 | `timing` を含むよう拡張。引数 `redact: bool = True` 追加（マスク仕様は §16.10） |
| `get_recent_websocket_messages` | 新規 | §16.3（`redact` 引数あり） |
| `get_summary` | 新規 | §16.6（`redact` 引数あり） |
| `search_requests` | 新規 | §16.7（`redact` 引数あり） |
| `export_har` | 新規 | §16.9（`redact` 引数あり） |

### 16.13 スコープ外（§11 の更新）

§11 で v1 の将来課題としていた「新規 `BrowserContext` への追従」は §16.5 で対応し、v2 のスコープに取り込む。それ以外の v1 スコープ外項目は v2 でも引き続き対象外とする。加えて、以下も v2 のスコープ外として明記する。

- リクエストのモック・書き換え（`page.route()` によるインターセプト）。observe-only という設計方針（§1）と根本的に衝突するため、必要になれば別ツールとして切り出す（本ツールに混在させない）。
- WebSocket フレームの HAR への含有（§16.9 に記載の通り仕様上不可）。
- JSONL 永続化ファイルのローテーション・自動削除（§16.11）。

### 16.14 オープン事項（実装前に要確認）

1. ~~§16.5: Playwright Python の `Browser` に、新規 `BrowserContext` 生成を通知する公開イベントが存在するか。~~ **解決**: `Browser.on("context", ...)` が存在する（型スタブで "Emitted when a new browser context is created." と確認）。ポーリング方式は不採用。
2. ~~§16.3: `connect_over_cdp()` で接続した既存 Chrome において `context.on("websocket")` が新規起動ブラウザと同様に発火するか。~~ **解決（ただし前提が誤りだったため修正）**: `websocket` イベントは `BrowserContext` ではなく `Page` に生える（`page.on("websocket")`）。§16.3 の記述を修正済み。
3. §16.4: `request.timing` の全フィールドが `on_response` の時点（`await response.text()` 呼び出し前後）で確定しているか。**部分解決**: Playwright の docstring に "Most of the timing values become available upon the response, `responseEnd` becomes available when request finishes" とあり、`responseEnd` は `on_response` 時点では未確定（`-1`）のままになりうることが分かった。`TimingInfo` はこれを許容する設計（§16.1）のため実装変更は不要だが、`get_summary` の「遅いリクエスト」判定は `timing` が未確定の場合 `response_timestamp - timestamp` にフォールバックする（§16.6 実装で対応済み）。
4. §16.10: body の JSON パースに失敗するケース（`multipart/form-data` 等）でのフィールド名マスキングをどこまでやるか。v2 初期実装は JSON body のみ対応とし、multipart は将来課題とする（未解決、現状のまま）。

## 17. v2 実装順序（フェーズ分け）

依存関係とリスクを踏まえ、次の順序を推奨する。

1. **フェーズ1（安全性最優先）**: §16.10 機密情報マスキング。既存ツールの挙動を変えるだけで新規ツールが不要な一方、最もリスクが高い項目のため他のすべてより先に入れる。
2. **フェーズ2（低リスクな機能追加）**: §16.8 ステータスコードフィルタ、§16.2 失敗リクエストの可視化、§16.4 タイミング情報。いずれも既存のイベント購読の延長で完結し、新規リスナー種別を増やさない。
3. **フェーズ3（参照系ツール追加）**: §16.6 `get_summary`、§16.7 `search_requests`。新規イベント購読は不要で、既存バッファに対する読み取り専用ロジックのみ。
4. **フェーズ4（新規イベント購読）**: §16.3 WebSocket 監視、§16.5 複数コンテキスト追従。実装済み（§16.14 のオープン事項 1, 2 は実装時に解決）。
5. **フェーズ5（永続化・外部連携）**: §16.9 HAR エクスポート、§16.11 JSONL 永続化。他項目に依存せず単独で完結するため優先度は最後でよい。
