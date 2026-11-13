# conoha-port-gate

ConoHa VPS を必要なときだけ作り、指定したポートだけを開けて、終わったら削除するツール。

- VPS はセッションごとに作成し、終了時にサーバー・ボリューム・セキュリティグループ・DNS を削除
- ポートはセッション専用のセキュリティグループで、プロファイルに書いた分だけ開放
- `server.sasnews.dev` の A レコード 1 本を更新し、`mc.sasnews.dev` などは静的 CNAME で解決
- 制御プロセスは `127.0.0.1` のみ。管理ページは Cloudflare Tunnel + Access で公開できる

## 必要なもの

- Python 3.11+
- ConoHa VPS 3.0 の API ユーザー
- Cloudflare の DNS 編集トークン
- 常時起動のサーバー（自宅サーバー可）

## インストール

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp config.example.yaml config.yaml
```

## 使い方

```bash
export CONOHA_API_PASSWORD='...'
export CLOUDFLARE_API_TOKEN='...'
export RATHOLE_TOKEN="$(openssl rand -hex 32)"

.venv/bin/conoha-port-gate --config config.yaml config-check
.venv/bin/conoha-port-gate --config config.yaml serve
```

管理ページ: `http://127.0.0.1:8787/`

```bash
conoha-port-gate --config config.yaml up mc --ttl 120 --wait
conoha-port-gate --config config.yaml status
conoha-port-gate --config config.yaml down
conoha-port-gate --config config.yaml reap
```

## API

`127.0.0.1:8787` で待ち受ける。認証は付けていないので、外部公開は管理ページの Cloudflare Tunnel のみにする。

| メソッド | パス | 用途 |
|---|---|---|
| `POST` | `/api/sessions` | 開始（202、`Idempotency-Key` 任意） |
| `GET` | `/api/sessions` | 一覧 |
| `GET` | `/api/sessions/{id}` | 状態・進捗 |
| `POST` | `/api/sessions/{id}/heartbeat` | TTL 延長 |
| `DELETE` | `/api/sessions/{id}` | 終了（202） |
| `POST` | `/api/reap` | 孤児削除 |
| `GET` | `/api/health` | ヘルス |

Discord Bot などからは localhost API を直接呼ぶ。

## 設定

`config.example.yaml` を参照。主な項目:

- `conoha`: リージョン、テナント ID、API ユーザー、フレーバー、イメージ、ボリューム
- `cloudflare`: API トークン、ゾーン、正規ホスト名（`server.sasnews.dev`）
- `rathole`: トークン、制御ポート、配布 URL
- `server`: バインド（loopback のみ）、ポート、同時セッション数
- `profiles`: サービス名、プロトコル、公開ポート、転送先、許可 CIDR

## セキュリティ既定値

- セキュリティグループはセッション専用に新規作成し、ingress 0 からプロファイル分だけ追加
- `protocol: null`（全プロトコル）や 0-65535 の ingress は作らない
- `0.0.0.0/0` を開けるには `public: true` の明示が必要
- SSH は既定で無効。有効時も自宅 IP `/32` のみ
- rathole 制御ポートは自宅 IP `/32` のみ
- OS 側も ufw で default deny（SG との二重防御）
- API 資格情報は環境変数のみ

## 注意

- ConoHa は停止しても課金が続く。課金を止めるには削除が必要
- 1 セッションの作成に 60〜120 秒かかる
- A レコード 1 本の束ねモードは同時 1 セッション
- VPS は自宅 IP を隠すが、DDoS を防ぐものではない

## ドキュメント

- [docs/design.md](docs/design.md)
- [docs/operations.md](docs/operations.md)
