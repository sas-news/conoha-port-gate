# conoha-port-gate

ConoHa VPS を必要なときだけ作り、指定したポートだけを開けて、終わったら削除するツール。

- VPS はセッションごとに作成し、終了時にサーバー・ボリューム・セキュリティグループ・DNS を削除
- ポートはセッション専用のセキュリティグループで、プロファイルに書いた分だけ開放
- `server.example.com` の A レコード 1 本を更新し、`mc.example.com` などは静的 CNAME で解決
- 制御プロセスは `127.0.0.1` のみ。管理ページは Cloudflare Tunnel + Access で公開できる

## 前提

### ConoHa VPS

- ConoHa VPS 3.0 のアカウント（**VPS の契約は不要**）
  - 初回は VPS 追加のフロー（プラン・OS 選択。右に料金が表示される）が出るが、選んで進むだけでは **契約は実行されず** 管理画面に入れる
  - 現在のコントロールパネルは Ver.3.0 のみ（旧バージョンの切替は存在しない）
- API ユーザー（コントロールパネル上部「VPS」→ 左メニュー「API」→「+ ユーザー」）
  - API ユーザーは 1 アカウント 1 つ。パスワードを設定する
  - 「API情報」からテナント ID とリージョン（例: `c3j1`）を控える
  - API ユーザーは全サービス操作権限を持つ（権限は変更できない）
- 使うフレーバー名とイメージ名
  - 512MB: **Debian 13**（Ubuntu 22.04 以降は 512MB で選べない）
  - 1GB 以上: Ubuntu 24.04 も可
- ブートボリュームの `volume_type`（分からなければ空で自動選択）
- SSH で入る場合のみ、登録済みの SSH キーペア名

### Cloudflare

- `example.com` のゾーンが Cloudflare で管理されている
- `Zone.DNS:Edit` 権限の API トークン（対象ゾーン限定）
- DNS レコード:

| 名前 | 型 | 値 | Proxy | TTL |
|---|---|---|---|---|
| `server` | A | `192.0.2.1`（初期は閉塞） | DNS only | 60 |
| `mc` | CNAME | `server.example.com` | DNS only | 300 |
| `ssh` | CNAME | `server.example.com` | DNS only | 300 |
| `bedrock` | CNAME | `server.example.com` | DNS only | 300 |
| `_minecraft._tcp.mc` | SRV | `0 5 25565 server.example.com.` | — | 60 |

管理ページを外部公開する場合のみ、Cloudflare Tunnel と Access も使う（`admin.example.com`）。

### 自宅側

- Python 3.11+ と [uv](https://docs.astral.sh/uv/)（または venv + pip）
- 常時起動のサーバー（自宅サーバー可）
- 公開したいサービス（Minecraft、SSH、Web など）が localhost で待ち受けている
- rathole クライアントを動かせること
- 外向きの HTTPS（ConoHa / Cloudflare API）と、VPS の制御ポート 2333/tcp への outbound が通ること
- 自宅のポート開放は不要（CGNAT でも可）

### ネットワーク

- 自宅のグローバル IPv4 は起動時に自動検出する。固定したい場合は `defaults.home_ip` に設定
- `server.example.com` は Cloudflare の DNS only。TCP/UDP の任意ポートはプロキシできない

## インストール

`cpg` をどこからでも使う場合（推奨）:

```bash
uv tool install .
uv tool update-shell   # PATH を設定（反映にはシェル再起動）
mkdir -p ~/.config/conoha-port-gate
cp config.example.yaml ~/.config/conoha-port-gate/config.yaml
```

リポジトリ内で開発する場合:

```bash
uv sync --extra dev
cp config.example.yaml config.yaml
# 以降は `uv run cpg ...` でも `cpg ...` でも動く
```

venv を使う場合:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp config.example.yaml config.yaml
```

## 初期設定

1. 設定ファイルを編集する（グローバルインストールなら `~/.config/conoha-port-gate/config.yaml`、リポジトリ内なら `./config.yaml`）。最低限、`conoha`（テナント ID、API ユーザー、フレーバー、イメージ）と `cloudflare`（ゾーン、正規ホスト名）を設定する。`config.example.yaml` は 512MB + Debian 13 が既定。1GB 以上で Ubuntu を使う場合は `flavor` / `image` / `volume_size_gb` / `hourly_yen` / `monthly_cap_yen` を変更する。
2. 環境変数を `~/.config/conoha-port-gate/env` に 600 で置く。`cpg` は起動時にこのファイルを自動で読む（`CONOHA_PORT_GATE_ENV` でパス変更可）。シェルで `source` する必要はない。

```bash
mkdir -p ~/.config/conoha-port-gate
install -m 600 /dev/null ~/.config/conoha-port-gate/env
editor ~/.config/conoha-port-gate/env
# CONOHA_API_PASSWORD=...
# CLOUDFLARE_API_TOKEN=...
# RATHOLE_TOKEN=...（32 バイト以上のランダム）
```

3. 設定を検証する。

```bash
cpg config-check
```

4. Cloudflare に上の DNS レコードを作成する（初回のみ）。

5. 自宅側の rathole クライアント設定を生成する。

```bash
cpg client-config mc > client.toml
```

`client.toml` を `/etc/rathole/client.toml` に置き、rathole クライアントを systemd などで常駐させる。サーバー側はセッション作成時に自動で配備される。

6. 制御プロセスを起動する。

```bash
cpg serve
```

管理ページは `http://127.0.0.1:8787/`。
Tailscale 内から見る場合:

```bash
tailscale serve --bg --https=8445 http://127.0.0.1:8787
tailscale serve status
```

`https://<machine>.<tailnet>.ts.net:8445/` で開ける（tailnet 内のみ）。Cloudflare Tunnel を使う場合は `admin.example.com` に向け、Access を設定する（[deploy/cloudflared.yml.example](deploy/cloudflared.yml.example)）。

## 常駐

`cpg serve` は制御プロセス。落ちると `up`/`down` ができなくなるので常駐させる。

- root 権限あり: `deploy/conoha-port-gate.service` を systemd に入れる
- ユーザー権限のみ: `supervisor` スクリプトで再起動ループを回す（[docs/operations.md](docs/operations.md) の 4.5）

## 管理ページ

Tailscale なら `https://<machine>.<tailnet>.ts.net:8445/`、Cloudflare Tunnel なら `admin.example.com`。

管理ページは **プロファイル中心ではなく「ポート表」中心** です。

- 上段の **プリセット**: ホスト名・TTL・flavor などの設定テンプレートを選ぶ
- **ポート表**: `service` / `tcp|udp` / 公開ポート / 転送先 / 許可CIDR / public を自由に追加・削除
- 「このポート構成で開く」で、表の内容がそのまま VPS の SG・nftables・rathole に反映される
- セッション行の `client.toml` から、追加したポート込みのクライアント設定を取得できる

### プリセットの追加・名称編集

管理ページの「プリセット管理」で、`name` / `host` / TTL / services JSON を編集できる。

- `config.yaml` のプリセット（`mc` / `ssh`）は **読み取り専用**
- 管理ページで追加したプリセットは SQLite に保存され、サーバー再起動後も残る
- 名前の変更、削除、services の変更が可能
- CLI: `cpg presets` / `cpg preset-save` / `cpg preset-rename` / `cpg preset-delete`
- API: `GET/POST /api/presets`, `PUT/DELETE /api/presets/{name}`

### サブドメインよりポートが本質

`mc.example.com` も `palworld.example.com` も、DNS 上は同じ VPS の IP を指す別名にすぎない。実際の振り分けは **公開ポート** で行う。

- 共通の入口: `server.example.com:<port>`
- `mc` / `palworld` などは **任意の別名**。CNAME を足しても IP は同じ
- Minecraft のように SRV が使えるプロトコルだけ、`_minecraft._tcp.palworld` → `server.example.com:25565` のような SRV でポートを隠せる
- それ以外は `server.example.com:8211` のようにポート指定で十分

つまり「サブドメインごとの区分け」は本質ではなく、**1 セッション = 1 VPS + 複数ポート**。プロファイルは設定プリセットにすぎない。

## 使い方

### セッションを開く

```bash
cpg up mc --ttl 120 --wait
```

`--wait` を付けると `active` になるまで待つ（通常 60〜120 秒）。完了すると接続先と IP が表示される。

公開ポートや転送先を変える場合:

```bash
cpg up mc --ttl 120 --wait \
  --port minecraft=25566 \
  --local minecraft=127.0.0.1:25565 \
  --allow minecraft=0.0.0.0/0
```

`--port` / `--local` / `--allow` は `SERVICE=値` で指定する。新しいサービスを足す場合:

```bash
cpg up mc --ttl 120 --wait \
  --add voice=127.0.0.1:2456 \
  --port voice=2456 \
  --allow voice=0.0.0.0/0 \
  --public voice
```

セッションに追加したサービス込みのクライアント設定:

```bash
cpg client-config --session <session-id>
```

プリセットのサービスを丸ごと置き換える場合:

```bash
cpg up mc --ttl 120 --wait --services-file ports.json
# ports.json = [{"name":"palworld","protocol":"udp","port":8211,"local_addr":"127.0.0.1:8211","allow":["0.0.0.0/0"],"public":true}]
```

### 状態を見る

```bash
cpg status
```

管理ページでも残り時間・概算コスト・IP を確認できる。

### 接続する

```bash
dig +short mc.example.com
mc.example.com:25565
```

DNS は TTL 60 秒。開始直後は反映待ちか、表示された IP へ直接接続する。

### 閉じる

```bash
cpg down
```

サーバー・ボリューム・SG・DNS が削除される。TTL を過ぎた場合も 30 秒ごとのリーパーが自動で削除する。

### 期限を延ばす

```bash
curl -sS -X POST http://127.0.0.1:8787/api/sessions/<id>/heartbeat \
  -H 'content-type: application/json' -d '{"extend_minutes":60}' | jq
```

### 孤児を回収する

```bash
cpg reap
```

### 外部プロセスから呼ぶ

`127.0.0.1:8787` の HTTP API を直接叩く。

```bash
curl -sS -X POST http://127.0.0.1:8787/api/sessions \
  -H 'content-type: application/json' \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"profile":"mc","ttl_minutes":120}' | jq
```

`202` とセッション ID が返る。`GET /api/sessions/{id}` を 3 秒間隔でポーリングし、`state=active` になったら接続先を表示する。認証は付けていないので、`127.0.0.1` バインドのまま使う。

## コマンド

`cpg` は `conoha-port-gate` の短縮エイリアス。どちらでも同じように動く。`uv tool install .` していない開発時は `uv run cpg ...`。
`--config` は省略可能（`$CONOHA_PORT_GATE_CONFIG` → `./config.yaml` → `~/.config/conoha-port-gate/config.yaml` → `/etc/conoha-port-gate/config.yaml` の順で探す）。

| コマンド | 内容 |
|---|---|
| `cpg config-check` | 設定の検証 |
| `cpg serve` | API + 管理ページ（既定 127.0.0.1:8787） |
| `cpg up PROFILE --ttl 120 --wait` | セッション開始 |
| `cpg down [ID]` | 終了（ID 省略で全セッション） |
| `cpg status [--json]` | 状態・残り時間・概算コスト |
| `cpg reap` | 期限切れ・孤児リソースの削除 |
| `cpg cloud-init PROFILE` | cloud-init の生成結果を表示 |
| `cpg client-config PROFILE` | 自宅側 rathole 設定を表示 |
| `cpg init-db` | SQLite の初期化 |

## 設定の要点

- `conoha.volume_size_gb`: 512MB プランは 30、それ以外は 100/200/500
- `conoha.key_name`: SSH を使う場合のみ。空なら SSH は開かない
- `server.bind`: loopback のみ。外部公開は Tunnel 経由の管理ページだけ
- `server.max_sessions`: 同時セッション数。A レコード 1 本の束ねモードは 1 を推奨
- `defaults.home_ip`: 空なら起動時に `api.ipify.org` で検出
- `defaults.relay_public`: rathole 制御ポートを全公開する場合のみ true
- 設定ファイルの場所: `--config`、`CONOHA_PORT_GATE_CONFIG`、`./config.yaml`、`~/.config/conoha-port-gate/config.yaml`、`/etc/conoha-port-gate/config.yaml` の順
- `profiles.*.services[].public`: `0.0.0.0/0` を開ける場合に必須

## `server.example.com` の動き

`server.example.com` は **セッション中だけ VPS の IPv4 を返す A レコード**（TTL 60）。待機中は `192.0.2.1` に戻す。

- セッション中: `server` / `mc` などが VPS の IP を返す
- セッション終了後: `192.0.2.1` を返す（接続不可）
- `mc.example.com` は `server` への CNAME。Minecraft は SRV で 25565 を省略できる

つまり「常に何かが動いている」のではなく、**開いている間だけ名前が現在の VPS を指す**。

## セキュリティ既定値

- SG はセッション専用に新規作成し、ingress 0 からプロファイル分だけ追加
- `protocol: null`（全プロトコル）や 0-65535 の ingress は作らない
- `0.0.0.0/0` を開けるには `public: true` の明示が必要
- SSH は既定で無効。有効時も自宅 IP `/32` のみ
- rathole 制御ポートは自宅 IP `/32` のみ
- Debian 13 は nftables、Ubuntu は ufw を cloud-init で設定（SG との二重防御）
- API 資格情報は環境変数のみ

## 注意

- ConoHa は停止しても課金が続く。課金を止めるには削除が必要
- ConoHa の Debian 13 テンプレートは **nftables が input drop / 22 のみ許可**。cloud-init で nftables に SG と同じ許可を追加する
- ConoHa は同一フレーバーの契約数に上限がある。既存 VPS が残っていると `cpg up` が 400 になるので、テスト VPS は削除する
- 1 セッションの作成に 60〜120 秒かかる
- 束ねモードは同時 1 セッション
- VPS は自宅 IP を隠すが、DDoS を防ぐものではない
- V3 パネルで SG を確認する手順: 上部「VPS」→ 左「サーバー」→ サーバーのネームタグをクリック → 詳細の折りたたみ「ネットワーク情報」を開く → 「セキュリティグループ」の「+」で `pg-<sid>-sg` を追加 → 保存。左メニュー「セキュリティ」→「セキュリティグループ」から SG 自体の作成・編集もできる
- それでも SSH 以外が全滅する場合は ConoHa の port security 側の制約の可能性がある

## ドキュメント

- [docs/design.md](docs/design.md)
- [docs/operations.md](docs/operations.md)
- [docs/admin-ui.md](docs/admin-ui.md) — 管理 UI の設計思想・仕様
