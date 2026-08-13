# Google Drive「ファイルアップロード／ファイル更新」直接API化 設計ドキュメント

## 1. 目的

Google Drive の Web UI（drive.google.com）で「ファイルのアップロード（新規作成）」「バージョン管理からの新版アップロード（既存ファイルの内容更新）」を実際に操作し、`network-monitor-mcp-py` でその通信を捕捉・分析した。本ドキュメントはその実測結果と、それに基づき直接 API を叩いて同じ操作を行うための設計をまとめる。

## 2. 検証方法

- 既存の Chrome（`--remote-debugging-port=9222`、ユーザーの実アカウントでログイン済み）に本 MCP サーバーで接続
- 元のタブ（作業中セッション）には触れず、新規タブを開いて `drive.google.com` を操作
- `content_types: "all"` でフィルタを設定し、以下を実施しながら通信を捕捉
  1. 新規タブ作成 → マイドライブ → `新規` → `ファイルのアップロード` → テストファイル（.txt, 100〜200バイト）を選択
  2. アップロード済みファイルを右クリック → `ファイル情報` → `版を管理` → `新版をアップロード` → 内容を変えたテストファイルを選択
- `get_recent_requests` / `get_request_detail`（`include_headers: true`）で該当リクエストの詳細（URL・ヘッダー・multipart body・レスポンス）を取得
- 検証後、作成したテストファイル2件は UI からゴミ箱に移動して後始末済み（ブラウザ・既存タブは無傷）

> 生の捕捉データ（今回のセッションのみのローカル一時ファイル）: `upload-capture.json` / `create-detail.json` / `update-detail.json` / `update-capture.json`

## 3. 観測結果サマリ：エンドポイント一覧

Drive の Web UI は公開ドキュメント化された Drive API v3 (`googleapis.com/upload/drive/v3/...`) ではなく、**内部/非公開の `v2internal` エンドポイント**を `clients6.google.com` に対して叩いていた。

| 操作 | Method | URL |
|---|---|---|
| 新規ファイルアップロード（作成） | `POST` | `https://clients6.google.com/upload/drive/v2internal/files` |
| 既存ファイルの内容更新（新版アップロード） | `PUT` | `https://clients6.google.com/upload/drive/v2internal/files/{fileId}` |

いずれも `uploadType=multipart` の multipart アップロード（メタデータ JSON + ファイル本体を1リクエストにまとめる方式）。今回のテストファイルは数百バイトと小さかったため resumable（チャンク分割）方式には切り替わらなかった — **大きいファイルでは `x-goog-upload-protocol: resumable` に分岐する可能性が高く、今回未検証**（§7 参照）。

### 3.1 共通クエリパラメータ

```
?openDrive=false
&reason=202
&syncType=0
&errorRecovery=false
&uploadType=multipart
&supportsTeamDrives=true
&fields=<非常に大きなフィールドマスク。drive#file の返却フィールドを網羅的に指定>
&pinned=true          # 版を「永続版」として保存するか
&convert=false         # Google 形式に変換するか
&key=<Web クライアント用 API キー>
```

`fields` は実測では巨大な文字列（レスポンスの `capabilities.*` を含む全フィールドをカンマ区切り指定）だったが、直接叩く場合は必要なフィールドだけに絞ってよい（後述の v3 API では通常数十文字で済む）。

## 4. 観測結果詳細：認証ヘッダー

両リクエストで共通して付与されていたヘッダー（値は伏せ字・一般化して記載。実際の値はセッションごとに変わる一時的なものなので再利用不可）:

| ヘッダー | 内容 |
|---|---|
| `authorization` | `SAPISIDHASH {ts}_{hash}_u SAPISID1PHASH {ts}_{hash}_u SAPISID3PHASH {ts}_{hash}_u`（§5 参照） |
| `x-goog-upload-protocol` | `multipart` |
| `x-goog-upload-header-content-length` | アップロードするファイル本体のバイト数 |
| `x-goog-upload-header-content-type` | ファイルの MIME タイプ |
| `x-goog-drive-client-version` | `drive.web-frontend_<ビルド日>_p0`（Web クライアントのバージョン文字列） |
| `x-goog-authuser` | `0`（マルチログイン時のアカウント番号） |
| `x-goog-ext-525001598-jspb` | 内部 RPC 用の opaque な base64 blob（gRPC-Web 的な内部ルーティング情報。直接叩く際は不要・送らなくても機能する想定） |
| `content-type` | `multipart/related; boundary="..."` |
| `referer` | `https://drive.google.com/` |

**重要な注意**: 本ツールが捕捉したヘッダーには `Cookie` が含まれていなかった。これは Chrome DevTools Protocol の `Network.requestWillBeSent`（Playwright の `Request.headers` の情報源）が **レンダラ生成時点のヘッダー**を報告し、ネットワークスタックが実送信直前に付与する `Cookie` ヘッダーは別イベント（`Network.requestWillBeSentExtraInfo`）でしか確認できないためと考えられる（Playwright はこれを公開していない）。実際には `.google.com` ドメインにスコープされた認証 Cookie（`SID` / `HSID` / `SSID` / `APISID` / `SAPISID` / `__Secure-1PSID` / `__Secure-3PSID` 等）がブラウザから自動送信されているはずで、直接 API を叩く際はこれらを明示的に付与する必要がある。

## 5. `SAPISIDHASH` 認証方式について

これは OAuth を経由せず、Google 自身の Web クライアント（gmail, drive, etc.）が１ファーストパーティ Cookie（`SAPISID`）から算出する軽量な署名方式（Google 公式の "SAPISID Hash" 方式、一部の Google API ドキュメントでも言及されている）。

```
timestamp = 現在の UNIX 時刻（秒）
hash      = SHA1("{timestamp} {SAPISID cookie の値} {origin}")   # 例: origin = "https://drive.google.com"
Authorization: SAPISIDHASH {timestamp}_{hash 16進数}
```

`SAPISID1PHASH` / `SAPISID3PHASH` は `__Secure-1PAPISID` / `__Secure-3PAPISID` Cookie を使った同様の亜種（新しい Cookie パーティショニング対応のため3種類が並列で送られている）。

この方式は **ブラウザで実際にログインしたセッションの Cookie が前提**であり、サーバー間連携のような「ブラウザなしでの直接 API 呼び出し」には本質的に不向き（Cookie の継続的な取得・更新が必要、ToS 上もリスク）。

## 6. 観測結果詳細：リクエストボディ（multipart）

2パート構成、`Content-Type: multipart/related; boundary="..."`。

**Part 1（メタデータ, JSON）:**
- 作成時: `{"title":"<ファイル名>","mimeType":"<MIME>","parents":[{"id":"<親フォルダID>"}],"modifiedDate":"<ISO8601>"}`
- 更新時: `{"originalFilename":"<ファイル名>","mimeType":"<MIME>","modifiedDate":"<ISO8601>"}`（`parents`/`title` は変更しないので省略される）

**Part 2（ファイル本体）:**
- `Content-Transfer-Encoding: base64`
- `Content-Length: <base64後のバイト数>`
- `Content-Type: <ファイルの MIME タイプ>`
- 本体: ファイル内容を base64 エンコードしたもの

## 7. 観測結果詳細：レスポンス

両方とも `200 OK` で `drive#file` リソース（**v2 API 形式**。`title`・`parents:[{id}]`・`fileSize`(文字列) など v3 とはフィールド名が異なる点に注意）を返す。主なフィールド:

```
kind, id, title, mimeType, fileExtension, version, headRevisionId,
parents:[{id}], fileSize, createdDate, modifiedDate,
owners:[{displayName, emailAddress, id, permissionId}],
capabilities: { canEdit, canDownload, canShare, ... 多数 },
alternateLink  # https://drive.google.com/file/d/{id}/view?usp=drivesdk
```

`version` フィールドが作成時 `"1"`、更新後は `"4"`（管理画面の一時保存版含む内部カウント）になっていることを確認 — 「更新」は同一 `id` のまま新しい版（revision）を積む操作であることが実測でも裏付けられた。

## 8. 未検証・限界事項

- **resumable アップロード未確認**: 今回のテストファイルは数百バイトのみ。大きいファイル（数十〜数百MB）では `x-goog-upload-protocol: resumable` に切り替わり、初期化リクエスト→アップロード URL 取得→チャンク PUT、という別プロトコルになる可能性が高い（Google の一般的なアップロードプロトコルの挙動）。実装時に大きいファイルで再検証することを推奨。
- **Cookie ヘッダーの実値は非取得**（§4 参照）。本ツール自体の制約であり、`network-monitor-mcp-py` の既知の限界としても記録しておく。
- `fields` マスクは Web UI 表示に必要な全フィールドを網羅しているため冗長。直接叩く場合は用途に応じて絞り込むこと。

## 9. 推奨設計：直接叩くなら公式 Drive API v3 + OAuth2

上記の `v2internal` エンドポイントは **非公開の内部 API**（ドキュメント無し、フィールド仕様・認証方式とも Google 側の都合で無予告に変更されうる、Cookie セッション窃用に等しくサービス利用規約上のリスクもある）。そのままの形で外部から直接叩くことは推奨しない。

同じ「アップロード」「内容更新」は、**公式かつ安定した Drive API v3** で等価に実現できる。今回の実測はその設計の裏付け・フィールド対応表として活用する。

### 9.1 認証
- OAuth 2.0（`https://www.googleapis.com/auth/drive.file` スコープ推奨。自分が作成したファイルのみで完結する用途ならこれで十分）
- サーバー間実行なら Service Account、ユーザー本人の Drive を操作するならユーザー同意の OAuth フロー（Web/Desktop/Installed App いずれか）

### 9.2 新規アップロード（§3 の `POST .../files` 相当）

```
POST https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart
Authorization: Bearer <OAuth access token>
Content-Type: multipart/related; boundary="boundary123"

--boundary123
Content-Type: application/json; charset=UTF-8

{"name": "<ファイル名>", "parents": ["<親フォルダID>"]}
--boundary123
Content-Type: <ファイルのMIMEタイプ>

<ファイル本体（生バイナリ。base64不要）>
--boundary123--
```

v2internal との違い: メタデータのキー名が `title`→`name`、`parents:[{id}]`→`parents:["id"]`（フラットな配列）。ファイル本体は base64 不要で生バイナリのまま送れる。

大きいファイルは `uploadType=resumable` を使う（初期化 POST → `Location` ヘッダーで払い出されたアップロードURLへ `PUT` でチャンク送信）。

### 9.3 内容更新（§3 の `PUT .../files/{fileId}` 相当）

```
PATCH https://www.googleapis.com/upload/drive/v3/files/{fileId}?uploadType=multipart
Authorization: Bearer <OAuth access token>
Content-Type: multipart/related; boundary="boundary123"

--boundary123
Content-Type: application/json; charset=UTF-8

{}
--boundary123
Content-Type: <ファイルのMIMEタイプ>

<新しいファイル本体>
--boundary123--
```

メタデータ部は空でよい（ファイル名・親を変えないなら）。`PATCH` メソッドで `files/{fileId}` を指定する点が v2internal の `PUT` と対応する。

### 9.4 クライアントライブラリでの実装（推奨）

生 HTTP を組み立てるより、公式クライアントライブラリの利用を推奨（multipart 組み立て・resumable 継続・リトライを内包）:

- Python: `google-api-python-client`（`drive_service.files().create(body=metadata, media_body=MediaFileUpload(path), fields="id").execute()` / `files().update(fileId=..., media_body=...)`)
- Node.js: `googleapis` パッケージ（`drive.files.create` / `drive.files.update`）

### 9.5 フィールド対応表（v2internal 観測値 → v3）

| v2internal (観測値) | v3 (公式API) |
|---|---|
| `title` | `name` |
| `parents: [{id: "..."}]` | `parents: ["..."]` |
| `fileSize` (string) | `size` (string, v3も文字列) |
| `alternateLink` | `webViewLink` |
| `headRevisionId` | 同名 (`headRevisionId`) |
| `mimeType` | 同名 |

## 10. まとめ・次のアクション

- 実測により、Drive Web UI の「アップロード」「新版アップロード」は内部 `v2internal` multipart API であることを確認した（§3〜7）
- 外部から直接叩く実装としては、この内部APIを模倣するのではなく **公式 Drive API v3 + OAuth2**（§9）を用いるのが安全・安定・保守可能
- 大きいファイルでの resumable プロトコルの実挙動は本ドキュメントでは未検証。必要なら数十MB級のファイルで再度 `network-monitor-mcp-py` を使って捕捉することを推奨
