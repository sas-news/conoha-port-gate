# 設計

## 1. 目的と非目的

**目的**: 自宅サーバーのサービスを、必要なときだけ ConoHa VPS 経由で公開する。使っていない間は ConoHa 上に課金対象を残さない。VPS の IP が変わっても固定ホスト名で接続できる。

**非目的**:
- Bot / UI の実装（本ツールは localhost API を提供する）
- 常時起動の公開サーバー
- DDoS 防御製品の代替
- 多人数・多テナント向けの SaaS

## 2. 決定事項

| 決定 | 内容 | 理由 |
|---|---|---|
| 制御プレーン | 常時起動サーバー上の Python プロセス（`conoha-port-gate serve`） | 作成に 60〜120 秒かかる処理を素直に扱える。Worker の無料枠 CPU/Cron/DO 制約を避けられる。Bot と同居でき、状態は SQLite |
| 外部公開 | 管理ページのみ Cloudflare Tunnel + Access | 自宅のポートを開けない。API は localhost のまま |
| 認証 | アプリ側は付けない（`127.0.0.1` バインド）。管理ページは Access | 「デフォルトで認証必須」を避ける。外部公開面は Tunnel の 1 ホストだけ |
| DNS | `server.example.com` の A 1 本だけ動的更新 | 更新点を 1 つに固定。サービス名は静的 CNAME/SRV |
| ポート | セッション専用 SG + OS ファイアウォール（nftables/ufw）の二重防御 | 全開放を構造的に防ぐ |
| 課金 | セッション終了時にサーバー・ボリューム・SG を削除 | ConoHa は停止では課金が止まらない |

### Worker 案を採らなかった理由

- VPS 作成が長く、HTTP リクエスト内で待てない。Durable Object の状態機械・alarm・無料枠を考える必要がある。
- Bot と同じサーバーに置けるなら、API を localhost に閉じられ、公開 API の認証問題が消える。
- デバッグはローカルのログ・SQLite の方が速い。
- 欠点は「制御プレーンが自宅サーバーに依存する」こと。systemd で常駐し、止まっても最悪の請求は月額上限で頭打ちにする（§8）。

## 3. 構成

```mermaid
flowchart LR
    subgraph HOME["自宅サーバー（常時起動）"]
        BOT["Bot / スクリプト"]
        PG["conoha-port-gate serve<br/>127.0.0.1:8787"]
        DB[("SQLite")]
        RC["rathole client"]
        SVC["ローカルサービス"]
        BOT -->|"localhost API"| PG
        PG <--> DB
        RC --> SVC
    end

    subgraph CF["Cloudflare"]
        TUN["Cloudflare Tunnel"]
        ACC["Access"]
        DNS["DNS<br/>server.example.com A / TTL60"]
    end

    subgraph CONOHA["ConoHa VPS（セッション中だけ）"]
        SG["SG pg-<sid>-sg"]
        VPS["使い捨て VPS<br/>rathole server"]
        VOL["pg-<sid>-vol"]
    end

    USER["利用者"] -->|"mc.example.com:25565"| DNS
    DNS --> VPS
    VPS -->|"outbound"| RC
    TUN --> ACC --> PG
    PG -->|"ConoHa API"| SG
    PG -->|"ConoHa API"| VPS
    PG -->|"Cloudflare API"| DNS
```

- 自宅からの outbound のみ。ルーターのポート開放は不要。
- 利用者のトラフィックは VPS で受ける。自宅のグローバル IP は公開されない。
- 管理ページは `admin.example.com` → Tunnel → `127.0.0.1:8787`。Access で保護。

## 4. セッションライフサイクル

### 4.1 状態

`queued → provisioning → active → closing → closed`、失敗は `failed`。

`provisioning` の内訳: `resolve → security-group → volume → server → boot → dns`。

### 4.2 作成

1. プロファイルと TTL を検証。自宅 IP を決定（`defaults.home_ip` か `api.ipify.org`）。
2. DB に `queued` で登録し、バックグラウンドタスクを開始。API は 202 を返す。
3. フレーバー・イメージ・ボリュームタイプを解決（キャッシュ）。
4. `pg-<sid>-sg` を作成。ingress 0 から、プロファイルの各ポート × 許可 CIDR のルールを追加。egress を許可。
5. `pg-<sid>-vol` を作成し `available` まで待つ。
6. cloud-init（rathole server + systemd + nftables/ufw）を base64 で渡してサーバー作成。ネームタグは `pg-<sid>-<exp>`。
7. `ACTIVE` + 公開 IPv4 までポーリング（最大 300 秒）。
8. `server.example.com` の A を新 IP に更新。
9. `active`。失敗時は作成済みリソースを逆順に削除し `failed`。

### 4.3 終了

1. `closing` に更新し、DNS を `192.0.2.1` に戻す（新規接続を止める）。
2. サーバー削除 → ボリューム削除 → SG ルール → SG 削除。
3. `closed`。各削除は 404 を成功として扱う（冪等）。

### 4.4 TTL とリーパー

- `expires_at = 開始 + TTL`（既定 120 分、最大 720 分）。
- 30 秒ごとに期限切れを `close`。
- 5 分ごとに孤児を掃除:
  - ネームタグ `pg-` が期限切れのサーバー
  - 名前 `pg-` の未使用ボリューム（15 分超）
  - 名前 `pg-` の未使用 SG
- 制御プレーンが落ちるとリーパーも止まる。systemd で再起動し、最悪でも月額上限（1,065 円）で頭打ち。

### 4.5 冪等性

- `Idempotency-Key` があれば同じセッションを返す。クライアントのリクエスト ID をそのまま使える。
- 同じプロファイルが `active` なら既存を返す。
- `max_sessions`（既定 1）を超える開始は 409。

## 5. ポート開放

### 5.1 三層

| 層 | 実体 | 役割 |
|---|---|---|
| L1 | ConoHa セキュリティグループ | VPS の外で ingress を制御。セッション専用 |
| L2 | nftables（Debian 13）/ ufw（Ubuntu） | default deny、許可ポート、SSH の制限、ログ |
| L3 | アプリ認証 | Minecraft ホワイトリスト、SSH 鍵、Web 認証 |

### 5.2 ルール生成

プロファイルの `services` から機械生成する。

```yaml
services:
  - {name: minecraft, protocol: tcp, port: 25565, local_addr: 127.0.0.1:25565, allow: ["0.0.0.0/0"], public: true}
  - {name: bedrock,   protocol: udp, port: 19132, local_addr: 127.0.0.1:19132, allow: ["0.0.0.0/0"], public: true}
  - {name: ssh,       protocol: tcp, port: 2222,  local_addr: 127.0.0.1:22,    allow_from_client_ip: true}
```

- 各サービス × 各 CIDR が 1 ルール。
- rathole 制御ポート（2333/tcp）は自宅 IP `/32`。`relay_public: true` のときだけ全公開。
- `debug_ssh: true` のときだけ SSH ポートを自宅 IP `/32` に追加。
- 同一 `(protocol, port)` の重複は設定エラー。
- `protocol: null` や 0-65535 の ingress は作らない。
- `0.0.0.0/0` / `::/0` は `public: true` がないと設定エラー。
- 1 セッション 100 ルール以内（実質 20 未満）。

### 5.3 OS 側

Debian 13 は `inet filter` の input が `policy drop`、22 のみ許可の状態で起動する。cloud-init が SG と同じ許可ポートを `nft add rule inet filter input ... accept` で追加し、`/etc/nftables.conf` に保存する。Ubuntu は ufw を default deny / allow outgoing にし、同じルールを追加する。SSH は `debug_ssh` 時のみ。ICMP は既定で閉じる。

### 5.4 制約

- ConoHa の SG にレート制限はない。`0.0.0.0/0` のゲームポートは DDoS の標的になり得る。
- Cloudflare プロキシは HTTP のみ。TCP/UDP のゲームは DNS only。
- VPS は自宅 IP を隠すが、DDoS を防ぐ製品ではない。必要なら Spectrum（有料）や OS の `hashlimit` を検討する。

## 6. DNS

- 動的: `server.example.com` A（TTL 60、DNS only）。開始で実 IP、終了で `192.0.2.1`。
- 静的: `mc.example.com` / `ssh.example.com` / `bedrock.example.com` の CNAME → `server`。Minecraft は SRV `_minecraft._tcp.mc` でポート省略可。
- 管理: `admin.example.com` は Cloudflare Tunnel + Access。DNS は Proxied。
- 閉塞時にレコードを消さない（NXDOMAIN のネガティブキャッシュ回避）。
- **DDNS クライアントは使わない**。IP は ConoHa の作成 API が返すので検出不要。VPS 上に Cloudflare 資格情報を置かずに済む。閉塞も制御プレーンが同時に行える。
- 詳細は [operations.md](operations.md) の DNS 節。

## 7. セキュリティ

| 脅威 | 対策 |
|---|---|
| 管理 API の露出 | `127.0.0.1` バインド。外部は Tunnel + Access の管理ページのみ |
| 自宅 IP の露出 | 利用者は VPS に接続。自宅は rathole の outbound のみ |
| 全ポート開放 | SG はセッション専用・ingress 0 から生成。`public: true` 必須 |
| 資格情報の漏洩 | ConoHa/Cloudflare/rathole の secret は環境変数のみ。VPS/Bot に置かない |
| VPS の侵害 | rathole は outbound。nftables/ufw で不要ポート閉塞。SSH は既定無効 |
| 孤児課金 | TTL + 30 秒リーパー + 5 分孤児掃除 + 月額上限 |
| ログ漏洩 | secret をログに出さない。API エラーは短縮 |

## 8. コスト

| プラン | 時間単価 | 月額上限 |
|---|---:|---:|
| 512MB | 1.3 円 | 751 円 |
| 1GB | 1.9 円 | 1,065 円 |
| 2GB | 3.7 円 | 2,033 円 |

週 1 回 × 2 時間（1GB）で約 16 円/月。待機中は 0 円。リーパーが全滅しても月額上限で頭打ち。

## 9. 障害時の挙動

| 障害 | 挙動 |
|---|---|
| 作成中に ConoHa エラー | 逆順にロールバックし `failed` |
| DNS 更新失敗 | 作成を失敗扱いにしてロールバック（課金を残さない）。ログに警告 |
| 制御プレーン停止 | 既存 VPS は残る。復旧後 `conoha-port-gate reap` で回収。最悪でも月額上限 |
| cloud-init 失敗 | ACTIVE でも接続不可。タイムアウトでロールバック（ログ確認） |
| Tunnel/Access 障害 | 管理ページは見えないが、Bot の localhost API は動く |
| 孤児ボリューム/SG | 5 分ごとの掃除で削除 |

## 10. 代替案

| 案 | 待機費 | 任意 TCP/UDP | 複雑さ | 判断 |
|---|---:|---|---|---|
| 本設計（サーバー常駐 + Tunnel） | 0 円 | ○ | 低〜中 | 採用 |
| Cloudflare Worker + DO | 0 円 | ○ | 中〜高 | 無料枠と状態管理が重い |
| 常時 VPS | 751〜1,065 円/月 | ○ | 低 | 要件未達 |
| VPS 停止運用 | 同額 | ○ | 低 | 停止でも課金 |
| Cloudflare Tunnel のみ | 0 円 | △（HTTP/SSH 中心） | 低 | HTTP だけなら最適 |
| Oracle Always Free | 0 円 | ○ | 中 | 常時無料。容量・停止リスク |

プロバイダ比較は [operations.md](operations.md) の付録。

## 11. 未確定・実機確認が必要な項目

1. ブートボリュームの `volume_type` 実値（設定で上書き可能。空なら自動選択）
2. フレーバー名・Ubuntu イメージ名の実表記（部分一致で解決）
3. ConoHa API のレート制限
4. SG ルールの反映遅延
5. サーバー削除→ボリューム削除の競合
6. cloud-init 完了検知（現状は ACTIVE + rathole 起動待ちではなく、利用者接続で確認）
7. cloud-init の `python3 -m zipfile` が Ubuntu イメージで動くか
8. rathole のサーバー側 UDP `type` 指定の可否
9. Cloudflare API のレート制限
10. ネームタグの最大文字数

## 12. 参考

- ConoHa: [料金](https://vps.conoha.jp/pricing/) / [停止中も課金](https://support.conoha.jp/common/faq/payment-q/billing-q/) / [サーバー作成](https://doc.conoha.jp/reference/api-vps3/api-compute-vps3/compute-create_vm-v3/) / [サーバー削除](https://doc.conoha.jp/reference/api-vps3/api-compute-vps3/compute-delete_vm-v3/) / [SG ルール](https://doc.conoha.jp/reference/api-vps3/api-network-vps3/network-create_secgprule-v3/)
- Cloudflare: [DNS TTL](https://developers.cloudflare.com/dns/manage-dns-records/reference/ttl/) / [Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) / [Access](https://developers.cloudflare.com/cloudflare-one/policies/access/)
- rathole: <https://github.com/rathole-org/rathole>
