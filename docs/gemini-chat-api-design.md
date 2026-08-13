# Gemini（gemini.google.com）チャット 内部API 調査ドキュメント

## 1. 目的

Gemini の Web UI（gemini.google.com/app）で最も基本的な操作である「チャットで1メッセージ送って応答を受け取る」、および「ファイルを添付してチャットする」を実際に行い、`network-monitor-mcp-py` でその通信を捕捉・分析した。本ドキュメントはその実測結果をまとめる。[google-drive-upload-api-design.md](./google-drive-upload-api-design.md) と同じ調査方針・フォーマットに揃えている。

## 2. 検証方法

- 既存の Chrome（`--remote-debugging-port=9222`、ユーザーの実アカウントでログイン済み）に本 MCP サーバーで接続
- 元のタブ（作業中セッション）には触れず、新規タブを開いて `gemini.google.com/app` を操作
- `content_types: "all"` でフィルタを設定し、以下を実施しながら通信を捕捉
  1. **単純チャット**: 新規タブ作成 → `gemini.google.com/app` へ遷移（新規チャット開始）→ プロンプト入力欄に「こんにちは、今日の天気について一言だけ教えてください。」と入力して送信 → 応答が返り切るまで待機
  2. **ファイルアップロード付きチャット**: 別の新規タブで `gemini.google.com/app` へ遷移 → 「アップロードとツール」→「ファイルをアップロード」から小さなテキストファイル（数十バイト）を選択 → 「添付したファイルの内容を一言で要約してください。」と入力して送信 → 応答が返り切るまで待機
- `get_recent_requests` / `get_request_detail`（`include_headers: true`）で該当リクエストの詳細（URL・ヘッダー・body・レスポンス）を取得
- 検証後、作成した会話・アップロードしたテストファイルはそのまま（削除等の後始末は不要な軽量な操作のため未実施。ブラウザ・既存タブは無傷）

## 3. 観測結果サマリ：エンドポイント一覧

Gemini の Web UI は、Google の内部フレームワークである **`batchexecute` / WIZ RPC**（Gmail・Drive・Search 等でも使われる Google 社内共通の RPC 基盤）を使っている。公開ドキュメント化された Gemini API（`generativelanguage.googleapis.com`）とは別物で、**エンドポイント自体が非公開・内部専用**。

| 用途 | Method | URL |
|---|---|---|
| チャットメッセージ送信・応答受信（本体） | `POST` | `https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate` |
| 使用量上限などの補助的なポーリング（例） | `POST` | `https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=VxUbXb&...` |
| チャットタイトル確定などの補助的なポーリング（例） | `POST` | `https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=aPya6c&...` |
| 会話コンテキスト取得（例：新規タブ表示時） | `POST` | `https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=PCck7e&...` |

`StreamGenerate` は `batchexecute` の亜種（単一 RPC 専用のエンドポイントが切られている形）で、送信したメッセージのプロンプト本文はここに乗る。`rpcids=VxUbXb` 等の汎用 `batchexecute` は UI がバックグラウンドで定期ポーリングしている補助 RPC で、今回の「チャット」の本質的な処理には無関係（利用上限表示や通知の取得など）。

### 3.1 共通クエリパラメータ

```
?bl=boq_assistant-bard-web-server_<ビルド日>_p0   # Web クライアントのビルドラベル
&f.sid=<フロントエンドセッションID>                  # ページロード時にサーバーから払い出される数値ID
&hl=ja                                              # UI言語
&_reqid=<リクエスト連番>                            # クライアント側でインクリメントする連番
&rt=c                                               # レスポンス形式（chunked JSON ストリーム、§6参照）
```

## 4. 観測結果詳細：認証

Drive の内部API（`clients6.google.com`）とは異なり、**`Authorization: SAPISIDHASH...` ヘッダーは付与されていなかった**（本ツールで捕捉した範囲では `authorization` ヘッダー自体が存在しない）。代わりに以下の2点で認証・改ざん防止をしている、典型的な WIZ/batchexecute 方式:

| 要素 | 内容 |
|---|---|
| Cookie（ブラウザが自動送信、本ツールでは非捕捉） | `.google.com` スコープの通常ログイン Cookie（`SID`/`HSID`/`SSID`/`__Secure-1PSID` 等）。認証の実体はこちら |
| `at` パラメータ（リクエストボディ内） | `at=ADR5zaq...:<timestamp>` という XSRF 対策トークン（"WIZ anti-XSRF token"）。ページロード時に埋め込まれたグローバル変数から取得され、以後のRPC呼び出し全てで使い回される |
| `f.sid` | ページロード時にサーバーが払い出すフロントエンドセッションID。会話単位ではなくページロード単位 |
| `referer: https://gemini.google.com/` | 必須。オリジンチェックに使われている可能性 |
| `x-same-domain: 1` | CSRF対策の簡易フラグ（同一オリジンからのXHRであることを示す） |

**重要な注意（Drive調査時と同じ限界）**: 本ツールが捕捉したヘッダーには `Cookie` が含まれていなかった。CDP の `Network.requestWillBeSent`（Playwright の `Request.headers` の情報源）は**レンダラ生成時点のヘッダー**を報告し、ネットワークスタックが実送信直前に付与する `Cookie` ヘッダーは別イベント（`Network.requestWillBeSentExtraInfo`）でしか確認できないため（[google-drive-upload-api-design.md §4](./google-drive-upload-api-design.md#4-観測結果詳細認証ヘッダー) と同一の制約）。実際には認証 Cookie がブラウザから自動送信されているはずで、直接叩く場合はこれらの明示的な付与が必要。

`at` トークンの取得元（ページHTML内に埋め込まれる `WIZ_global_data` 等のグローバル変数）は今回未追跡（§8参照）。

## 5. 観測結果詳細：リクエストボディ（`StreamGenerate`）

`Content-Type: application/x-www-form-urlencoded;charset=UTF-8` の1パラメータ `f.req` に、**二重にJSON化された巨大な配列**が入る（Googleのjspb/protobuf-over-JSON形式で、フィールドは名前ではなく配列上の位置で意味を持つ）。

```
f.req = [
  null,
  "<内側JSON文字列（下記）>"
]
```

内側JSON（要旨。角括弧の位置に意味があり公開スキーマは存在しない）:

```jsonc
[
  ["こんにちは、今日の天気について一言だけ教えてください。", 0, null, null, null, null, 0],  // [0] プロンプト本文
  ["ja"],                                             // UI言語
  ["", "", "", null, null, null, null, null, null, ""], // 空スロット多数（添付ファイル等？未検証）
  "<非常に長い opaque な base64風文字列>",              // クライアント状態トークン（用途未特定）
  "fbb127bbb056c959",                                 // ブラウザ/セッション由来と思われる固定ID
  null, [0], 1, null, null, 1, 0, /* ... 大量の null/数値スロット ... */,
  "230806B8-1088-4D56-B6D9-737CBA6F54A7",             // クライアント生成の GUID（リクエストトレース用と推測）
  /* ... さらに null/数値スロットが続く ... */
]
&at=<XSRFトークン>:<timestamp>&
```

- プロンプト本文以外のフィールドはほぼ `null` かフラグ的な数値で、意味の特定には追加検証（複数回・複数条件でのdiff比較）が必要（§8）。
- 新規会話開始時は会話ID系のフィールドが `null`。2ターン目以降は §7 の会話IDがこの中のどこかのスロットに乗ると推測されるが、今回は1ターンのみの検証のため未確認。

## 6. 観測結果詳細：レスポンス（chunked JSON ストリーム）

`rt=c` 指定時のレスポンスは SSE ではなく、Google 独自の**アンチハイジャッキング・プレフィックス + 長さ接頭辞つきJSONチャンクの連続**という形式。

```
)]}'

<チャンク1のバイト長>
<チャンク1のJSON配列>
<チャンク2のバイト長>
<チャンク2のJSON配列>
...
```

- 先頭の `)]}'` は Google API 共通の [JSON hijacking 対策プレフィックス](https://cloud.google.com/vertex-ai/docs)（そのままではJSONとしてparseできないようにする既知の慣習）。クライアントはこれを除去してから1行おきに「長さ／JSON」を読み進める。
- 各チャンクは `["wrb.fr", <rpcid or null>, "<内側JSON文字列>", ...]` の形。`StreamGenerate` はストリーミング応答なので、**生成中のテキストを差分ではなく「その時点までの全文」で複数チャンクに分けて返す**（実測: 「こんにちは！」→「こんにちは！今日の東京（目黒区周辺）は雨が降りやすく…」→ ... → 確定版、の順で同一メッセージが尻上がりに伸びていく）。
- 最終チャンク付近で以下の情報が確定する:
  - 会話ID: `c_17d77cc269f55a93`（この会話に固有、以後の継続会話で使う想定）
  - ターン（応答）ID: `r_8c1c47fe33235e22`
  - 応答テキストの候補ID: `rc_0bd7fa630c8e648c`
  - 使用モデル名: `"3.6 Flash"`（UI上の「Flash」表示に対応する内部名と推測）
  - 会話タイトル自動生成結果: `"今日の天気：東京（目黒区）"`

## 7. 会話の継続について

`c_<hex>`（conversation id）・`r_<hex>`（reply id）がレスポンスに含まれることから、2ターン目以降のリクエストではこれらを `f.req` 内のどこかのスロットに載せて送信し、サーバー側に会話コンテキストを紐付けていると推測される。**今回は1メッセージのみの検証のため、これらIDをリクエスト側でどう使うかは未確認**（§8）。

## 8. 未検証・限界事項

- **`at` トークンの取得元**: ページHTML埋め込みのグローバル変数（`WIZ_global_data` 等）を追跡していない。直接叩く実装ではまずページを1回ロードしてこの値をパースする必要があるはず。
- **2ターン目以降のリクエスト形式**: 会話継続時に `f.req` のどのスロットに `c_.../r_...` を載せるか未確認。
- **`f.req` 内の大量の `null`/opaque スロットの意味**: 添付ファイル・ツール利用（画像生成、Web検索等）・モデル選択（Flash/Pro切替）などに対応すると推測されるが、複数パターンの差分比較をしていないため未特定。
- **Cookie ヘッダーの実値は非取得**（§4 参照、`network-monitor-mcp-py` 自体の既知の限界）。
- 今回は Web 検索を伴わない単純な質問だったが、レスポンス中に `"google", ["Google Search", ...]` という一時的なツール呼び出し表示が挟まっていた（実際の検索結果本文は今回未確認）。ツール利用時のレスポンス構造は別途検証が必要。

## 9. 推奨設計：直接叩くなら公式 Gemini API（Google AI）

上記の `BardFrontendService/StreamGenerate`（`batchexecute` 系）は非公開の内部APIであり（フィールド仕様が位置依存の jspb、ドキュメント無し、認証もブラウザCookie前提）、Drive内部APIと同様の理由で**直接叩く実装は推奨しない**（無予告な仕様変更・利用規約上のリスク・Cookieセッション窃用に等しい構造）。

同じ「メッセージを送って応答を得る」は、**公式の Gemini API**（`generativelanguage.googleapis.com`、Google AI Studio 発行の APIキー、または Vertex AI 経由）で安定して実現できる。

### 9.1 認証
- APIキー（`x-goog-api-key` ヘッダー、または `?key=` クエリ）、または Vertex AI 経由なら OAuth2/サービスアカウント

### 9.2 チャット（非ストリーミング）

```
POST https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent
x-goog-api-key: <APIキー>
Content-Type: application/json

{
  "contents": [
    {"role": "user", "parts": [{"text": "こんにちは、今日の天気について一言だけ教えてください。"}]}
  ]
}
```

### 9.3 ストリーミングが必要な場合

```
POST https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse
```
Server-Sent Events で差分チャンクが返る（§6の独自形式と違い標準的なSSE）。

### 9.4 クライアントライブラリでの実装（推奨）

- Python: `google-genai`（`client.models.generate_content(model="gemini-2.5-flash", contents="...")`)
- Node.js: `@google/genai`

会話継続は §6/§7 のような内部IDではなく、**クライアント側で `contents` 配列に過去のターンを積んで毎回全文を送る**（もしくは `chats.create()` のようなセッションヘルパーを使う）方式になる。

## 10. まとめ・次のアクション

- 実測により、Gemini Web UI のチャット送信は `batchexecute` 系の内部RPC（`BardFrontendService/StreamGenerate`）であることを確認した（§3〜6）
- 認証は Drive（`SAPISIDHASH`）とは異なり、**Cookie + `at` XSRFトークン**という素朴な組み合わせだった（§4）
- レスポンスは SSE ではなく、Google独自の「アンチハイジャッキングprefix + 長さ接頭辞JSONチャンク」形式（§6）
- 外部から直接叩く実装としては、この内部APIを模倣するのではなく **公式 Gemini API（`generativelanguage.googleapis.com`）+ APIキー**（§9）を用いるのが安全・安定・保守可能
- 会話継続時のリクエスト形式（§7）とツール利用時（Web検索等）のレスポンス構造（§8）は本ドキュメントでは未検証。必要なら複数ターンの会話やツール利用を伴う操作で再度 `network-monitor-mcp-py` を使って捕捉することを推奨
