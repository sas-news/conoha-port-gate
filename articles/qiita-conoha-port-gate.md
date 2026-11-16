# ConoHaの時間課金VPSを「使い捨てポート転送サーバー」にした話

> タグ: ConoHa, VPS, rathole, nftables, Python

## 作ったもの

自宅で動かしているサービスを、必要なときだけ外部公開するための小さなツールを作りました。

- 使うとき: ConoHa API で VPS を 1 台作る
- 公開: 自宅の rathole クライアントから VPS へトンネルを張り、VPS の公開ポートを自宅サービスへ転送する
- 終わるとき: TTL または明示的な close で VPS・ボリューム・セキュリティグループを削除する
- 待機中: VPS は存在しない

```console
$ cpg up mc --ttl 30 --wait
id       : 5f3c1a2b
profile  : mc
state    : active (done 100%)
host     : mc.example.com
ip       : 203.0.113.10
expires  : 2026-11-16T12:30:00+00:00 (残り 30 分)

$ nc -vz mc.example.com 25565
Connection to mc.example.com 25565 port [tcp/*] succeeded!

$ cpg down
closing: 5f3c1a2b (mc)
```

固定 VPS を常時契約せず、**「使うときだけ生えて、終われば消えるポート転送サーバー」** として使います。

## なぜ常時 VPS ではないのか

自宅サーバーを外部公開する方法はいくつかあります。

- 自宅のルーターでポートを開ける
- 固定 VPS を借りて、そこから自宅へトンネルを張る
- 何らかのトンネルサービスを使う

自宅のポートを直接開けると、自宅のグローバル IP がそのまま公開されます。固定 VPS を経由すれば自宅 IP は隠せますが、使わない時間も VPS の料金を払い続けることになります。

今回ほしかったのは、**「遊ぶときだけ公開して、終わったら消える」** という形でした。ConoHa VPS は時間課金なので、API で作成と削除を自動化すれば、待機中の VPS を 0 台にできます。

> これは DDoS 対策ではありません。自宅 IP を直接出さないための構成です。

## 構成

```mermaid
flowchart LR
  Client[外部のクライアント] -->|mc.example.com:25565| VPS[ConoHa VPS<br>rathole server]
  VPS -->|リバーストンネル| Home[自宅の rathole client]
  Home --> Local[127.0.0.1:25565]
  API[cpg serve] -->|作成/削除| VPS
  API -->|A レコード更新| DNS[Cloudflare DNS]
```

1 セッション = 1 台の VPS + 1 つのボリューム + 1 つのセキュリティグループです。1 台の中に複数の公開ポートを持たせられます。

`mc.example.com` は `server.example.com` への CNAME です。実際の振り分けはサブドメインではなく **公開ポート** で行います。

## 1 セッションの流れ

1. `cpg up` が ConoHa API でボリュームと VPS を作成する
2. セッション専用のセキュリティグループを作り、許可ポートだけ ingress に追加する
3. cloud-init が rathole server を起動し、OS 側のファイアウォールにも同じポートを許可する
4. Cloudflare の `server.example.com` の A レコードを新しい VPS の IP に更新する
5. 自宅の rathole client が VPS に接続し、公開ポートを自宅の `127.0.0.1:25565` などへ転送する
6. TTL 超過または `cpg down` で、A レコードを `192.0.2.1` に戻し、VPS・ボリューム・SG を削除する

削除後に ConoHa 上へ VPS・ボリューム・SG が残っていないことを確認しています。

## 実装の要点

### ConoHa API で VPS を作る

ConoHa VPS 3.0 の API は OpenStack 準拠です。最低限必要なのは次の 4 つでした。

- イメージからボリュームを作成
- そのボリュームを `block_device_mapping_v2` で指定してサーバーを作成
- セッション用のセキュリティグループとルールを作成
- cloud-init の `user_data` を渡す

512MB の時間課金フレーバーは `g2l-t-c1m512`、Debian 13 のイメージは `debian-13.5` でした。イメージ API のホストはリージョンごとに変わるので、実際のエンドポイントはコントロールパネルの API 情報から確認してください。

### cloud-init で rathole とファイアウォールを設定する

VPS 側では rathole server を systemd で起動し、公開ポートを `bind_addr` に設定します。

```toml
[server]
bind_addr = "0.0.0.0:2333"
default_token = "..."

[server.transport]
type = "noise"

[server.transport.noise]
pattern = "Noise_NK_25519_ChaChaPoly_BLAKE2s"
local_private_key = "..."

[server.services.minecraft]
bind_addr = "0.0.0.0:25565"
```

自宅側は同じサービス名で、ローカルの転送先を指定します。

```toml
[client]
remote_addr = "mc.example.com:2333"
default_token = "..."

[client.transport]
type = "noise"

[client.transport.noise]
pattern = "Noise_NK_25519_ChaChaPoly_BLAKE2s"
remote_public_key = "..."

[client.services.minecraft]
local_addr = "127.0.0.1:25565"
```

### ここでハマった: Debian 13 の nftables

セキュリティグループで 25565/tcp を `0.0.0.0/0` に許可しても、外部からは timeout しました。22 番だけは開いています。`ufw` は入っていません。

VPS の中で確認すると、原因は Debian 13 テンプレートの **nftables** でした。

```console
$ nft list ruleset
table inet filter {
  chain input {
    type filter hook input priority filter; policy drop;
    iif "lo" accept
    ct state established,related accept
    tcp dport 22 accept
  }
}
```

セキュリティグループはクラウド側、nftables は OS 側の別レイヤーです。SG で許可しても、OS の input が drop ならパケットは届きません。

cloud-init では、nftables の `inet filter` があればそこに追加し、なければ ufw を使うようにしました。

```bash
if command -v nft >/dev/null 2>&1 && nft list table inet filter >/dev/null 2>&1; then
  nft add rule inet filter input tcp dport 25565 accept
  nft add rule inet filter input ip saddr 203.0.113.10/32 tcp dport 2333 accept
  nft list table inet filter > /etc/nftables.conf
  systemctl enable nftables
else
  ufw allow 25565/tcp
  ufw allow from 203.0.113.10 to any port 2333 proto tcp
  ufw --force enable
fi
```

この「SG は正しいのに nftables が 22 番しか許可していない」という落とし穴は、既に [ConoHaのVPSのポートに穴をあけて外部通信できるようにした](https://blog.lycolia.info/0745) で詳しく書かれています。本記事では、それを cloud-init で自動化した点だけ補足します。

### DNS と TTL

- セッション中: `server.example.com` の A レコードを VPS の IP にする
- 終了後: `192.0.2.1` に戻す
- `mc.example.com` は `server.example.com` への CNAME
- Minecraft のように SRV が使えるものは、SRV でポートを省略できる

TTL は 60 秒にしています。閉じた直後に古い IP が残る場合があるので、DNS キャッシュには注意してください。

TTL の回収は別プロセスで回しています。VPS を消し忘れると時間課金が続くため、**「削除できたことを確認する」** ところまでを 1 セットにしています。

## デモ

検証用の TCP サーバーを自宅の `127.0.0.1:25565` で起動し、`cpg up` で VPS を 1 台作ります。

```console
$ cpg up mc --ttl 30 --wait
...
host     : mc.example.com
ip       : 203.0.113.10
state    : active

$ printf 'hello\n' | nc -w 3 mc.example.com 25565
hello
```

`cpg down` 後は、ConoHa 上に VPS・ボリューム・SG が残っていないこと、DNS が `192.0.2.1` に戻っていることを確認します。

```console
$ cpg down
$ cpg status
# セッションなし
```

## 注意したこと

- **セキュリティグループと nftables を同じ許可リストにする**  
  片方だけ開けても通信できません。許可ポートを増やすときは両方に反映します。
- **SSH は公開しない**  
  rathole の制御ポートは自宅 IP の `/32` に限定し、SSH も必要なときだけ自宅 IP から許可します。
- **TTL と削除確認**  
  時間課金なので、停止ではなく削除まで行います。TTL 超過時の回収処理も必須です。
- **ConoHa のプラン上限**  
  同じフレーバーの VPS を残したまま次のセッションを作ると、プラン上限で作成に失敗することがあります。検証用 VPS は削除してから次を作ります。
- **過剰な公開をしない**  
  `0.0.0.0/0` は必要なポートだけ。管理用ポートは自宅 IP に絞ります。

## まとめ

- 固定 VPS を常時契約せず、必要なときだけ ConoHa API で VPS を作る構成にした
- rathole で自宅サービスへ転送し、DNS はセッション中だけ VPS を指す
- 削除まで自動化して、待機中の VPS を 0 台にした
- Debian 13 では SG とは別に **nftables** の許可が必要だった

「常時動かすサーバー」ではなく、**「使うときだけ生やすサーバー」** という使い方も、時間課金 VPS の面白いところだと思います。
