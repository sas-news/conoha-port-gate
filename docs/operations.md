# 運用

## 1. 前提

- 常時起動のサーバー（自宅サーバー可）で `cpg serve` を動かす。Python 3.11+。
- `uv`（推奨）または venv + pip。
- ConoHa VPS 3.0 のアカウントと API ユーザー。
- `example.com` の DNS が Cloudflare で管理されている。
- 管理ページだけ外部公開する。Cloudflare Tunnel + Access を使う。

## 2. ConoHa の準備

### 2.1 初回だけ VPS を契約する

API ユーザーを作るにはコントロールパネルの VPS メニューが必要で、VPS 契約がないと契約ページへ誘導される。初回だけ手動で 1 台契約する。

- 512MB を選ぶ場合: OS は **Debian 12**（Ubuntu 22.04 以降は 512MB では選択できない）
- 1GB 以上を選ぶ場合: Ubuntu 24.04 も選べる
- 契約後、コントロールパネル上部「VPS」→ 左メニュー「API」が表示される
- API ユーザー作成後、初回 VPS は削除してよい（API で VPS 一覧が取れることを確認してから）

### 2.2 API ユーザーを作る

1. コントロールパネル `https://www.conoha.jp/login/` にログインする。
2. 上部メニュー「VPS」→ 左メニュー「API」を開く。
3. 「APIユーザー」の「+ ユーザー」を押し、パスワードを設定して保存する。
4. 「API情報」→「テナント情報」「エンドポイント」でテナント ID、リージョン（例 `c3j1`）、エンドポイントを確認する。

ConoHa に「API キー」という単一のキーはない。API ユーザー名とパスワードでトークンを発行し、そのトークンで API を呼ぶ。API ユーザーは 1 アカウント 1 つで、権限は変更できない（全サービス操作可能）。

### 2.3 その他

1. SSH キーペアを登録する場合、`conoha.key_name` に名前を設定。SSH を使わないなら空でよい。
2. フレーバーとイメージの実名を確認する（`conoha.flavor` / `conoha.image` は部分一致）。
3. ボリュームタイプが分かるなら `conoha.volume_type` に設定。空なら API から自動選択する。

## 3. Cloudflare の準備

### 3.1 API トークン

- `Zone.DNS:Edit` を `example.com` のみに付与。
- 環境変数 `CLOUDFLARE_API_TOKEN` に入れる。Global API Key は使わない。

### 3.2 DNS レコード（初回だけ）

| 名前 | 型 | 値 | Proxy | TTL |
|---|---|---|---|---|
| `server` | A | `192.0.2.1`（初期は閉塞） | DNS only | 60 |
| `mc` | CNAME | `server.example.com` | DNS only | 300 |
| `ssh` | CNAME | `server.example.com` | DNS only | 300 |
| `bedrock` | CNAME | `server.example.com` | DNS only | 300 |
| `_minecraft._tcp.mc` | SRV | `0 5 25565 server.example.com.` | — | 60 |
| `my` | Tunnel の CNAME | `<UUID>.cfargotunnel.com` | Proxied | Auto |

- `server` は **A 1 本だけ**。Worker/アプリが毎セッション更新する。
- 閉塞はレコード削除ではなく `192.0.2.1` への差し替え（ネガティブキャッシュ回避）。
- Minecraft Java は `mc.example.com` だけで SRV 解決。Bedrock は `bedrock.example.com:19132`。

### 3.3 Tunnel と Access

1. `cloudflared tunnel create conoha-port-gate` でトンネル作成。
2. [deploy/cloudflared.yml.example](../deploy/cloudflared.yml.example) を `/etc/cloudflared/config.yml` にコピーし、Tunnel ID と credentials を設定。
3. `cloudflared tunnel route dns conoha-port-gate admin.example.com`。
4. Cloudflare Access で `admin.example.com` を保護（許可するメールアドレスのみ）。
5. `systemctl enable --now cloudflared`。

`cpg serve` は `127.0.0.1:8787` のみ。Tunnel の ingress はこのアドレスだけを指す。

## 4. インストール

```bash
sudo useradd --system --home /opt/conoha-port-gate --shell /usr/sbin/nologin conohagate
sudo mkdir -p /opt/conoha-port-gate /etc/conoha-port-gate /var/lib/conoha-port-gate
sudo chown conohagate:conohagate /var/lib/conoha-port-gate
# ソースを /opt/conoha-port-gate に配置
cd /opt/conoha-port-gate
uv sync --frozen

sudo cp config.example.yaml /etc/conoha-port-gate/config.yaml
sudo chmod 600 /etc/conoha-port-gate/config.yaml
sudo editor /etc/conoha-port-gate/config.yaml

sudo install -m 600 /dev/null /etc/conoha-port-gate/env
sudo editor /etc/conoha-port-gate/env
# CONOHA_API_PASSWORD=...
# CLOUDFLARE_API_TOKEN=...
# RATHOLE_TOKEN=...（32 バイト以上のランダム）

sudo cp deploy/conoha-port-gate.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now conoha-port-gate
sudo systemctl status conoha-port-gate
```

初回確認:

```bash
sudo -u conohagate /opt/conoha-port-gate/.venv/bin/conoha-port-gate --config /etc/conoha-port-gate/config.yaml config-check
curl -s http://127.0.0.1:8787/api/health | jq
```

## 5. 運用手順

### 開く

```bash
cpg up mc --ttl 120 --wait
```

Bot やスクリプトからは `POST http://127.0.0.1:8787/api/sessions` に `{"profile":"mc","ttl_minutes":120}` を投げ、`GET /api/sessions/{id}` を 3 秒間隔でポーリングする。

### 状態

```bash
cpg status
curl -s http://127.0.0.1:8787/api/sessions | jq
```

### 閉じる

```bash
cpg down          # 全セッション
cpg down <id>
```

### 延長

```bash
curl -sS -X POST http://127.0.0.1:8787/api/sessions/<id>/heartbeat \
  -H 'content-type: application/json' -d '{"extend_minutes":60}' | jq
```

### 強制回収

```bash
cpg reap
```

### 管理ページ

`https://admin.example.com/`（Access ログイン後）。表示は 5〜15 秒ごとに更新。IP はここで確認できる。

## 6. トラブルシュート

| 症状 | 確認 | 対処 |
|---|---|---|
| `config-check` で環境変数エラー | `env` の secret 名 | `/etc/conoha-port-gate/env` を修正 |
| セッションが `failed` | `systemctl status` とログ | `error` を確認。ConoHa のクォータ/API 制限を疑う |
| 起動するが接続できない | SG 一覧、ufw、rathole | `conoha-port-gate cloud-init` の出力と ConoHa コンソールを比較 |
| DNS が古い IP | `dig server.example.com` | TTL 60 秒待つ。管理ページの IP へ直結 |
| 孤児が残る | `conoha-port-gate status` / ConoHa コンソール | `reap`。改善しなければログ |
| 管理ページが見えない | `systemctl status cloudflared`、Access | Tunnel と ingress を確認 |
| 課金が止まらない | ConoHa の VPS/ボリューム一覧 | サーバー・ボリューム・SG を手動削除 |

ログ:

```bash
journalctl -u conoha-port-gate -f
journalctl -u cloudflared -f
```

DB:

```bash
sqlite3 /var/lib/conoha-port-gate/conoha-port-gate.db 'select id,profile,state,step,error from sessions order by created_at desc limit 20;'
```

## 7. 初回に確認する項目

1. `volume_type` の実値（`ConoHa /volumes/types`）
2. フレーバー名・イメージ名（部分一致で解決できるか）
3. SG ルール作成直後に接続できるか（反映遅延）
4. サーバー削除→ボリューム削除が 409 にならないか
5. cloud-init ログ（`/var/log/cloud-init-output.log` をコンソールで確認）
6. rathole の UDP サービス（Bedrock）が通るか
7. Cloudflare API のレート制限（連続作成時）
8. ネームタグの最大文字数

## 8. 付録: 他プロバイダ

| プロバイダ | 国内 | 1GB 級 | 停止時 | 備考 |
|---|---|---|---|---|
| ConoHa VPS | ○ | 1.9 円/h（512MB 1.3 円） | 課金継続 → 削除 | 本ツールの既定 |
| Vultr | 東京/大阪 | $0.007/h ≈ 1.05 円 | destroy まで課金 | API が簡潔 |
| Linode | 東京/大阪 | $0.0075/h ≈ 1.1 円 | 削除まで課金 | API が簡潔 |
| UpCloud | 東京 | €5〜7/月 | Flexible は CPU/RAM 停止 | 要確認 |
| AWS Lightsail | 東京 | $7/月 ≈ 1.4 円/h | 削除まで課金 | 固定 IP 込み |
| AWS EC2 / GCP | 東京/大阪 | 秒課金 | 停止で disk/IP 課金 | 構成が重い |
| Oracle Always Free | 東京/大阪 | 0 円（2 OCPU/12GB） | — | 容量・停止リスク |
| Cloudflare Tunnel | — | 0 円 | — | HTTP/SSH 向け |

どのプロバイダでも「停止では課金が止まらない」ものが多い。待機 0 円は削除が条件。
