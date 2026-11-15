# 管理 UI 設計思想・仕様

## 目的

`cpg` の管理画面を、**ポートを開くための一時 VPS** という本質に合わせて作り直す。
プロファイルやサブドメインを主役にせず、**Session（一時 VPS） / Preset（再利用する設定） / Port（公開入口）** の 3 つだけを扱う。

## 設計思想

1. **ポートが主役**
   - 外部から見える入口は `server.sasnews.dev:<port>`。
   - サブドメインは同じ IP への任意の別名であり、振り分けの単位ではない。
2. **画面ごとに 1 つの仕事**
   - Dashboard: いま何が動いているか、次に何をするか。
   - 新規セッション: ポートを決めて開く。
   - プリセット: よく使うポート構成を保存・編集する。
   - セッション詳細: 状態・接続先・client.toml・閉じる。
3. **JSON を書かせない**
   - 通常操作はすべて行追加/削除のフォーム。
   - JSON は API / CLI の上級者向けに限定。
4. **入力中に画面を再描画しない**
   - フォーム画面は auto-refresh しない。
   - 状態更新は Dashboard / 詳細のみ。
5. **危険な操作は明示**
   - `public`（0.0.0.0/0）は明示チェック。
   - 閉じる/削除は確認。
6. **モバイルでも使える**
   - 1 カラム、大きめのタップ領域、横スクロールする表。

## 画面とルート

| 画面 | ルート | 役割 |
|---|---|---|
| Dashboard | `GET /` | 稼働中セッション、新規作成、プリセットへの導線 |
| 新規セッション | `GET /new` | プリセット選択、TTL、ポート表、開く |
| 新規セッション実行 | `POST /new` | セッション作成 → 詳細へ |
| プリセット一覧 | `GET /presets` | custom の追加・編集・削除 |
| プリセット保存 | `POST /presets/save` | 追加/名称変更/内容更新 |
| プリセット削除 | `POST /presets/{name}/delete` | custom のみ |
| セッション詳細 | `GET /sessions/{id}` | 状態、ポート、client.toml、閉じる |
| セッション終了 | `POST /sessions/{id}/close` | 削除 |

## データモデル

### Session

- `id`, `state`, `progress`, `host`, `ip`, `expiresAt`, `estimatedCostYen`
- `services[]`: `name`, `protocol`, `port`, `localAddr`, `allow[]`, `public`

### Preset

- `name`, `host`, `ttlMinutes`, `services[]`
- `source`: `config`（YAML、読み取り専用） / `custom`（SQLite、編集可）

### Port

- `name`: rathole service 名（`[a-z0-9-]{1,32}`）
- `protocol`: `tcp` / `udp`
- `port`: 公開ポート
- `localAddr`: `HOST:PORT`
- `allow`: CIDR の配列。空なら自宅 IP のみ
- `public`: `0.0.0.0/0` を許可する場合に必要

## 画面仕様

### Dashboard

- 稼働中セッションをカード/表で表示
- 各セッション: profile, state, IP, 公開ポート, 残り, 概算, 詳細/閉じる
- 主ボタン: 「新規セッション」
- 副ボタン: 「プリセット」
- canonical host と「待機中は DNS が 192.0.2.1」を表示

### 新規セッション

- プリセット選択（config + custom）
- TTL（分）
- ポート表: service / proto / 公開ポート / 転送先 / 許可CIDR / public
- 行追加・削除
- プリセット変更で表をプリセット内容に置換
- 「この構成で開く」
- エラーは上部にメッセージ。入力中は auto-refresh しない

### プリセット

- config は一覧表示のみ（読み取り専用バッジ）
- custom は編集・削除
- 編集フォーム: name / host / TTL / ポート表
- 名称変更は name を変えて保存（元 name は hidden）
- 削除は確認ダイアログ

### セッション詳細

- 状態、IP、host、残り、概算
- ポート表
- `client.toml` を表示 + コピー
- 「閉じる」確認
- provisioning 中は 5 秒ごとに再読み込み（フォームなし）

## API / CLI との関係

- UI は既存の `SessionManager` と `/api/*` を使う。
- API は完全な制御を維持する:
  - `POST /api/sessions` の `services`
  - `GET/POST/PUT/DELETE /api/presets`
  - `GET /api/sessions/{id}/client-config`
- CLI は `cpg up`, `cpg presets`, `cpg preset-*`, `cpg client-config`。

## 受け入れ条件

- [ ] 新規セッション画面で、プリセットを選び、ポートを追加して開ける
- [ ] config プリセットは編集・削除できない
- [ ] custom プリセットを追加・名称変更・削除できる
- [ ] セッション詳細で client.toml をコピーできる
- [ ] フォーム入力中に auto-refresh で消えない
- [ ] モバイル幅で主要操作ができる
- [ ] Dashboard から 1 タップで新規作成/詳細/閉じるに進める
