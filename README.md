# portgate

ConoHa VPS を「使うときだけ作って、終わったら消す」ポートゲート。

自宅サーバーのサービスを、必要なときだけ ConoHa VPS 経由で公開する。VPS はセッションごとに作り直し、終了時にサーバー・ボリューム・セキュリティグループ・DNS をすべて削除する。ConoHa は停止中も課金されるため、待機費を 0 円にするには削除が必要になる。

- 待機中: ConoHa 上に課金対象を残さない（0 円/月）
- 利用中: 1.3〜1.9 円/時（1 時間未満も 1 時間課金）
- ポート: セッション専用のセキュリティグループで、プロファイルに書いた分だけ開ける
- 名前: `server.sasnews.dev` の A レコード 1 本を更新。`mc.sasnews.dev` などは静的 CNAME
- 制御: 常時起動サーバー上の Python プロセス。`127.0.0.1` のみ。管理ページだけ Cloudflare Tunnel + Access

## なぜ Worker ではなくサーバー常駐か

VPS 作成は 60〜120 秒かかる。Worker だと無料枠の CPU/Cron 制約と Durable Object の状態管理が必要になる。Discord Bot と同じサーバーに Python プロセスを置けば、Bot は `http://127.0.0.1:8787` を叩くだけでよく、状態は SQLite に置ける。管理ページだけ Cloudflare Tunnel で外に出し、Access で保護する。自宅のポート開放は不要。

## 構成

```text
Discord Bot ──localhost──> portgate serve ──HTTPS──> ConoHa API
                               │                    Cloudflare DNS API
                               └── cloudflared tunnel ──> my.sasnews.dev (Access)

利用者 ──TCP/UDP──> 使い捨て VPS (rathole) ──outbound──> 自宅 rathole client
```

## クイックスタート

必要なもの: Python 3.11+、ConoHa の API ユーザー、Cloudflare の DNS 編集トークン。

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp config.example.yaml config.yaml
# config.yaml を編集し、環境変数を設定
export CONOHA_API_PASSWORD='...'
export CLOUDFLARE_API_TOKEN='...'
export RATHOLE_TOKEN="$(openssl rand -hex 32)"

.venv/bin/portgate --config config.yaml config-check
.venv/bin/portgate --config config.yaml serve
```

管理ページは `http://127.0.0.1:8787/`。外部公開する場合だけ Cloudflare Tunnel を `my.sasnews.dev` に向け、Access を設定する（[deploy/cloudflared.yml.example](deploy/cloudflared.yml.example)）。

## コマンド

| コマンド | 内容 |
|---|---|
| `portgate config-check` | 設定の検証 |
| `portgate serve` | API + 管理ページを起動（既定 127.0.0.1:8787） |
| `portgate up PROFILE --ttl 120 --wait` | セッション開始（`--wait` で完了まで待つ） |
| `portgate down [ID]` | 終了（ID 省略で全セッション） |
| `portgate status [--json]` | 状態・残り時間・概算コスト |
| `portgate reap` | 期限切れ・孤児リソースの削除 |
| `portgate cloud-init PROFILE` | cloud-init の生成結果を表示（デバッグ用） |
| `portgate client-config PROFILE` | 自宅側 rathole クライアント設定を表示 |

## HTTP API（localhost）

| メソッド | パス | 用途 |
|---|---|---|
| `POST` | `/api/sessions` | 開始（202、`Idempotency-Key` 任意） |
| `GET` | `/api/sessions` | 一覧 |
| `GET` | `/api/sessions/{id}` | 状態・進捗 |
| `POST` | `/api/sessions/{id}/heartbeat` | TTL 延長 |
| `DELETE` | `/api/sessions/{id}` | 終了（202） |
| `POST` | `/api/reap` | 孤児削除 |
| `GET` | `/api/health` | ヘルス |

認証は付けていない。`127.0.0.1` バインドが前提で、外部からは Cloudflare Tunnel 経由の管理ページだけ。Bot は localhost から呼ぶ。

## セキュリティの既定値

- セキュリティグループはセッション専用に新規作成し、ingress 0 からプロファイル分だけ追加
- `protocol: null`（全プロトコル）や 0-65535 の ingress は作らない
- `0.0.0.0/0` を開けるには設定で `public: true` の明示が必要
- SSH は既定で無効。有効時も自宅 IP `/32` のみ
- rathole 制御ポートは自宅 IP `/32` のみ（`relay_public: true` で解除可）
- OS 側も ufw で default deny（SG との二重防御）
- API 資格情報は環境変数のみ。リポジトリに置かない

## 注意

- ConoHa は**停止しても課金が続く**。課金を止めるには削除が必要。
- 1 セッションの作成に 60〜120 秒かかる。
- 束ねモード（A レコード 1 本）は同時 1 セッション。複数同時は `max_sessions` と DNS 設計の変更が必要。
- ゲームポートを `0.0.0.0/0` に開けると DDoS の標的になり得る。VPS は自宅 IP を隠すが、DDoS を防ぐものではない。
- 制御プレーンが止まると TTL 回収も止まる。systemd で常駐させ、最悪でも月額上限で頭打ちにする。

## ドキュメント

- [docs/design.md](docs/design.md) — 設計（ライフサイクル、DNS、ポート、コスト、障害）
- [docs/operations.md](docs/operations.md) — セットアップ、運用手順、トラブルシュート、確認事項
