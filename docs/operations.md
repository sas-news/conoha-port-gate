# セットアップと運用

ConoHa のアカウント準備から、Cloudflare、サーバー設定、最初のセッションまでを順に進める。

## 0. 全体の順序

1. ConoHa: API ユーザー作成（VPS の契約は不要）→ テナント ID / リージョンを控える
2. Cloudflare: API トークン → DNS レコード → Tunnel / Access（管理ページのみ）
3. サーバー: `uv` と `cpg` を入れる → `config.yaml` と環境変数
4. 自宅側: rathole クライアントを常駐
5. 制御プロセス: `cpg serve` を systemd で常駐
6. 最初のセッション: `cpg up` → 接続 → `cpg down`

## 1. 前提

- 常時起動のサーバー（自宅サーバー可）。Python 3.11+ と `uv`。
- ConoHa VPS 3.0 のアカウント。
- `example.com` の DNS が Cloudflare で管理されている。
- 管理ページを外部公開する場合のみ Cloudflare Tunnel と Access を使う。
- 自宅のポート開放は不要。外向き HTTPS と VPS の 2333/tcp への outbound が通ればよい。

## 2. ConoHa

### 2.1 VPS を契約する必要はない

初回は VPS 追加のフロー（プラン・OS 選択。右側に料金が表示されてちょっと怖い）が表示されるが、プランと OS を選んで進むだけでは **契約は実行されず** そのまま管理画面に入れる。API ユーザーの作成に VPS の契約は不要。

- 512MB: OS は **Debian 13**（Ubuntu は最小メモリ 1GB のため 512MB では選べない）
- 1GB 以上: Ubuntu 24.04 も選べる
- 実際に VPS を契約したいときは、同じフローの最後まで進めればよい

### 2.2 API ユーザーを作る

1. [ConoHa ログイン](https://www.conoha.jp/login/) からログインする。
2. 上部メニュー「VPS」→ 左メニュー「API」を開く。
3. 「APIユーザー」の「+ ユーザー」を押し、パスワードを設定して保存する。
4. 「API情報」→「テナント情報」「エンドポイント」で以下を控える。

| 項目 | 例 | config |
|---|---|---|
| テナント ID | `xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx` | `conoha.tenant_id` |
| API ユーザー名 | `c3j1xxxxxx` | `conoha.api_user` |
| API ユーザーのパスワード | （設定したもの） | 環境変数 `CONOHA_API_PASSWORD` |
| リージョン | `c3j1`（エンドポイントのホスト名から） | `conoha.region` |

- ConoHa に「API キー」という単一のキーはない。API ユーザー名＋パスワードでトークンを発行する。
- API ユーザーは 1 アカウント 1 つ。権限は変更できない（全サービス操作可能）。
- パスワードは ConoHa アカウントのパスワードではなく、API ユーザーに設定したもの。

### 2.3 SSH キー（任意）

VPS に SSH で入る場合だけ、コントロールパネルで SSH キーを登録し、`conoha.key_name` に名前を設定する。使わないなら空でよい（`debug_ssh: false`）。

## 3. Cloudflare

### 3.1 API トークン

1. Cloudflare ダッシュボード → プロフィール → API トークン → トークンを作成。
2. テンプレート「ゾーン DNS の編集」を使い、対象ゾーンを `example.com` のみにする。
3. 権限が `Zone.DNS:Edit` だけであることを確認して作成。
4. 値を環境変数 `CLOUDFLARE_API_TOKEN` に入れる。Global API Key は使わない。

### 3.2 DNS レコード（初回だけ）

`server` は閉塞用のプレースホルダから始める。サービス名は静的 CNAME で `server` を指す。

| 名前 | 型 | 値 | Proxy | TTL |
|---|---|---|---|---|
| `server` | A | `192.0.2.1`（閉塞） | DNS only | 60 |
| `mc` | CNAME | `server.example.com` | DNS only | 300 |
| `ssh` | CNAME | `server.example.com` | DNS only | 300 |
| `bedrock` | CNAME | `server.example.com` | DNS only | 300 |
| `_minecraft._tcp.mc` | SRV | `0 5 25565 server.example.com.` | — | 60 |

- `server` の A は `cpg` がセッションごとに更新する。TTL 60。
- 閉塞時は `192.0.2.1`。レコード削除はしない（ネガティブキャッシュ回避）。
- Minecraft Java は `mc.example.com` だけで SRV 解決。Bedrock は `bedrock.example.com:19132`。
- `admin` は Tunnel が自動作成する（次節）。

### 3.3 Cloudflare Tunnel（管理ページを外部公開する場合）

`cpg serve` は `127.0.0.1:8787` のみ。外部から見たい場合だけ Tunnel を使う。

```bash
# cloudflared のインストール（Debian/Ubuntu）
curl -fsSL -o /tmp/cloudflared.deb \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
sudo dpkg -i /tmp/cloudflared.deb

cloudflared tunnel login
cloudflared tunnel create conoha-port-gate
cloudflared tunnel route dns conoha-port-gate admin.example.com
```

`/etc/cloudflared/config.yml`:

```yaml
tunnel: <TUNNEL_ID>
credentials-file: /etc/cloudflared/<TUNNEL_UUID>.json

ingress:
  - hostname: admin.example.com
    service: http://127.0.0.1:8787
  - service: http_status:404
```

```bash
sudo cloudflared service install
sudo systemctl enable --now cloudflared
```

### 3.4 Cloudflare Access

1. Zero Trust → Access → Applications → Add an application → Self-hosted。
2. Application domain に `admin.example.com` を指定。
3. Policy を `Allow`、Include に自分のメールアドレスを指定。
4. 保存。`https://admin.example.com/` にアクセスすると Access のログインになる。

アプリ側に認証は付けていない。`127.0.0.1` バインドなので、外部に出るのは Tunnel 経由の管理ページだけ。

## 4. サーバー側

### 4.1 インストール

```bash
# uv（未導入なら）
curl -LsSf https://astral.sh/uv/install.sh | sh

git clone https://github.com/sas-news/conoha-port-gate.git
cd conoha-port-gate

# どこからでも cpg を使う場合
uv tool install .
uv tool update-shell

# リポジトリ内で開発する場合
uv sync --extra dev
```

### 4.2 設定ファイル

```bash
cp config.example.yaml config.yaml
```

`config.yaml` の主な項目:

| 項目 | 値 |
|---|---|
| `conoha.tenant_id` | API 情報のテナント ID |
| `conoha.api_user` | API ユーザー名 |
| `conoha.region` | `c3j1` など |
| `conoha.flavor` | `g2l-t-c1m512`（1GB なら `g2l-t-c2m1`） |
| `conoha.image` | `debian-13.5`（1GB 以上で Ubuntu なら `ubuntu-24.04`） |
| `conoha.volume_size_gb` | 512MB は 30、1GB 以上は 100 |
| `conoha.key_name` | SSH キー名（任意） |
| `cloudflare.zone` | `example.com` |
| `cloudflare.canonical` | `server.example.com` |
| `rathole.token` | ランダムな 32 バイト以上 |

`config.example.yaml` は **512MB + Debian 13** が既定。`rathole.noise_private_key` / `noise_public_key` は `rathole --genkey x25519` の出力を設定する（両方空なら tcp）。1GB 以上で Ubuntu を使う場合は `flavor` / `image` / `volume_size_gb` / `hourly_yen` / `monthly_cap_yen` を変更する。

### 4.3 環境変数

```bash
sudo mkdir -p /etc/conoha-port-gate
sudo install -m 600 /dev/null /etc/conoha-port-gate/env
sudo editor /etc/conoha-port-gate/env
```

```bash
CONOHA_API_PASSWORD='API ユーザーのパスワード'
CLOUDFLARE_API_TOKEN='Cloudflare の DNS 編集トークン'
RATHOLE_TOKEN="$(openssl rand -hex 32)"
```

`cpg` は起動時に `~/.config/conoha-port-gate/env` を自動で読む（`CONOHA_PORT_GATE_ENV` で変更可）。シェルで `source` する必要はない。systemd では `EnvironmentFile` を使う。`config.yaml` と `env` は Git にコミットしない。

### 4.4 検証

```bash
cpg config-check
```

### 4.5 起動

```bash
cpg serve
```

`http://127.0.0.1:8787/` で管理ページ。

**ユーザー権限しかない場合は systemd が使えないので、supervisor スクリプトで常駐させる。**

```bash
mkdir -p ~/.local/state/conoha-port-gate
cat > ~/.local/state/conoha-port-gate/supervise.sh <<'SH'
#!/bin/sh
while true; do
  "$HOME/.local/bin/conoha-port-gate" serve \
    --db "$HOME/.local/share/conoha-port-gate/portgate.db" \
    >> "$HOME/.local/share/conoha-port-gate/serve.log" 2>&1
  sleep 5
done
SH
chmod +x ~/.local/state/conoha-port-gate/supervise.sh
nohup ~/.local/state/conoha-port-gate/supervise.sh >/dev/null 2>&1 &
```

`cpg` は `~/.config/conoha-port-gate/env` を自動で読むので、supervisor 経由でも環境変数の再読み込みは不要。

root 権限があり systemd を使う場合:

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
sudo editor /etc/conoha-port-gate/env

sudo cp deploy/conoha-port-gate.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now conoha-port-gate
sudo systemctl status conoha-port-gate
```

## 5. 自宅側 rathole クライアント

### 5.1 rathole のインストール

```bash
curl -fsSL -o /tmp/rathole.zip \
  https://github.com/rathole-org/rathole/releases/download/v0.5.0/rathole-x86_64-unknown-linux-gnu.zip
python3 -m zipfile -e /tmp/rathole.zip /tmp/rathole
sudo install -m 755 /tmp/rathole/rathole /usr/local/bin/rathole
```

### 5.2 クライアント設定

```bash
cpg client-config mc > /tmp/client.toml
sudo mkdir -p /etc/rathole
sudo install -m 600 /tmp/client.toml /etc/rathole/client.toml
```

`/etc/systemd/system/rathole-client.service`:

```ini
[Unit]
Description=rathole client
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/rathole /etc/rathole/client.toml
Restart=always
RestartSec=3
LimitNOFILE=1048576
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now rathole-client
```

クライアントは `mc.example.com:2333` へ outbound 接続する。DNS はセッション開始時に VPS の IP へ切り替わる。

## 6. Tailscale で管理ページを見る

`cpg serve` は `127.0.0.1:8787` のまま、Tailscale 経由で自分の端末から見る。

```bash
tailscale serve --bg --https=8445 http://127.0.0.1:8787
tailscale serve status
```

`https://<machine>.<tailnet>.ts.net:8445/` が管理ページ。tailnet 内だけに公開され、Tailscale の ACL で制御される。443/8443/8444 が使用中なら 8445 以降を使う。

## 7. 最初のセッション

```bash
cpg up mc --ttl 120 --wait
```

`active` になると接続先と IP が表示される。DNS は TTL 60 秒。

```bash
cpg status
dig +short mc.example.com
mc.example.com:25565
```

終了:

```bash
cpg down
```

サーバー・ボリューム・SG・DNS が削除される。TTL 超過も 30 秒ごとのリーパーが削除する。

## 8. Bot / スクリプトから呼ぶ

`127.0.0.1:8787` の HTTP API を直接叩く。認証はないので localhost のまま使う。

```bash
curl -sS -X POST http://127.0.0.1:8787/api/sessions \
  -H 'content-type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"profile":"mc","ttl_minutes":120}' | jq
```

`202` とセッション ID が返る。`GET /api/sessions/{id}` を 3 秒間隔でポーリングし、`state=active` になったら接続先を表示する。

| メソッド | パス | 用途 |
|---|---|---|
| `POST` | `/api/sessions` | 開始（202） |
| `GET` | `/api/sessions` | 一覧 |
| `GET` | `/api/sessions/{id}` | 状態・進捗 |
| `POST` | `/api/sessions/{id}/heartbeat` | TTL 延長 |
| `DELETE` | `/api/sessions/{id}` | 終了（202） |
| `POST` | `/api/reap` | 孤児削除 |
| `GET` | `/api/health` | ヘルス |

## 9. 管理ページの詳細設定

管理ページはポート表で構成する。プリセットでホスト・TTL を選び、ポート表に service / proto / 公開ポート / 転送先 / 許可 CIDR / public を追加して開始する。サブドメインは同じ IP への別名で、実際の振り分けは公開ポート。CLI でも同じ:

```bash
cpg up mc --ttl 120 --wait --port minecraft=25566 --local minecraft=127.0.0.1:25565
```

公開ポートを変えた場合、自宅側 rathole の `client.toml` も合わせる。サーバー側は cloud-init が新しいポートで rathole を起動し、SG と nftables も同じポートを許可する。

## 10. トラブルシュート

| 症状 | 確認 | 対処 |
|---|---|---|
| 512MB が選べない | OS が Ubuntu になっていないか | Debian 13 を選ぶ。Ubuntu は 1GB 以上 |
| 初回に VPS 追加の画面が出る | 初回のみ | 契約せずに進めば管理画面に入れる（料金表示は出るが、この時点では契約されない） |
| API メニューがない | 上部メニューが VPS 以外（WING など）を見ている | 上部「VPS」→ 左メニュー「API」を開く。現在のパネルは Ver.3.0 のみで切替は存在しない |
| API 認証に失敗する | API ユーザー名とパスワードか | アカウントのパスワードではなく API ユーザーのパスワード |
| image / flavor が見つからない | テンプレート名が違う | `conoha.image` / `conoha.flavor` を実際の名前に変更 |
| 起動するが接続できない | SG / nftables / rathole | `nft list ruleset` で input が 22 のみ drop になっていないか確認。Debian 13 は ufw ではなく nftables。V3 パネルは「VPS」→「サーバー」→ ネームタグ →「ネットワーク情報」→ SG の「+」 |
| DNS が古い | TTL 60 秒 | 待つ。管理ページの IP へ直接接続 |
| 管理ページが見えない | cloudflared / Access | `systemctl status cloudflared`、ingress、Access ポリシー |
| 課金が止まらない | VPS / ボリューム / IP | サーバー・ボリューム・SG を手動削除。`cpg reap` |

ログ:

```bash
journalctl -u conoha-port-gate -f
journalctl -u cloudflared -f
```

## 11. 初回チェックリスト

- [ ] `cpg config-check` が通る
- [ ] `cpg up` で 120 秒以内に `active` になる
- [ ] `mc.example.com:25565` に接続できる
- [ ] 許可していない IP からは接続できない
- [ ] `cpg down` 後、ConoHa の VPS / ボリューム / SG が 0 になる
- [ ] `server.example.com` が `192.0.2.1` を返す
- [ ] 翌月の請求が 0 円（ドメイン除く）
