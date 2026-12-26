# テーブル定義（段階1・削った形）

PostgreSQL + Django 6.1。状態の値と移り方は [state-transitions.md](state-transitions.md) が正とする。

## 1. 共通の決まり

- 主キーは`bigint`。URLに出る`events`、`albums`、`photos`だけは`uuid`型の列にULIDを入れて主キーにする。
- 日時は`timestamptz`（UTCで保存、画面は日本時間）。全テーブルに`created_at`、変更されるものに`updated_at`を置く（以下の表では省略）。
- 金額は円の整数（`integer`、税込）。税率は1万分率の整数（10% = 1000）。
- 状態は`varchar`と`CHECK`制約で持つ。
- 外部キーは特記がなければ`RESTRICT`（Djangoの`PROTECT`）。
- 「NULL可」と書いていない列は`NOT NULL`。
- ログイン、二要素、セッション、ジョブのテーブルは、Django・allauth・procrastinateのものを使う。

## 2. 全体の関係

```mermaid
erDiagram
  price_lists ||--o{ products : has
  price_lists ||--o{ events : used_by
  events ||--o{ albums : has
  albums ||--o{ photos : has
  events ||--o{ access_codes : has
  access_codes ||--o{ access_code_albums : allows
  albums ||--o{ access_code_albums : allowed_by
  photos ||--o{ deletion_requests : about
  events ||--o{ orders : has
  orders ||--|{ order_items : has
  photos ||--o{ order_items : sold_as
  products ||--o{ order_items : priced_by
  order_items ||--o| download_grants : gives
  orders ||--|| payments : paid_by
  payments ||--o{ refunds : has
  payments ||--o{ disputes : has
  orders ||--o{ order_links : opened_by
  orders ||--o{ email_messages : notifies
```

カートはテーブルにせず、セッションに写真IDと商品IDだけを持つ。

## 3. 設定とアカウント

### users

最初から独自のユーザーモデルにする（後からの変更が難しいため）。段階1は全員が運営者。

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| email | varchar(254) | 小文字にそろえて一意。ログインに使う |
| password | varchar(128) | Djangoの形式 |
| display_name | varchar(100) | |
| is_active / is_staff / is_superuser | boolean | |

### site_settings（1行だけ）

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| id | smallint | `CHECK (id = 1)` |
| seller_name / representative / address / phone / email | varchar | 特定商取引法の表示用 |
| invoice_number | varchar(14) | NULL可。`T`＋数字13桁 |
| about_text / tokushoho_text / privacy_text / terms_text / refund_policy_text | text | 公開ページと最終確認の文面 |
| brand_color | varchar(7) | 購入画面の基本の色。初期値`#1F5A43` |
| watermark_text | varchar(100) | |
| download_days / download_max_count | smallint | 初期値30 / 100。1以上。回数は写真1枚ごと |

### storage_usage（1行だけ）

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| bytes / files | bigint / integer | 保存先にある全ファイルの大きさと数 |
| level | smallint | 知らせた段階（0、80、95）。同じ段階で何度も知らせないため |
| measured_at | timestamptz | 数えた日時 |

## 4. Catalog

### price_lists

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| name | varchar(100) | |

### products

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| price_list_id | FK | |
| kind | varchar(20) | 段階1は`download`だけ |
| name | varchar(100) | |
| price | integer | 税込。50以上（Stripeの円の最低額。実装時に再確認） |
| tax_rate_bp | smallint | 1000 |
| is_active | boolean | |

一意: `price_list_id` ただし `kind = 'download' AND is_active`（有効なDL商品は価格表に1つ）。

### events

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| id | uuid | ULID |
| name | varchar(200) | |
| shot_on | date | NULL可 |
| price_list_id | FK | |
| status | varchar(20) | `draft` `published` `closed` `purging` `purged` |
| sales_end_at | timestamptz | |
| purge_after | timestamptz | `CHECK (purge_after >= sales_end_at)` |
| purged_at | timestamptz | NULL可 |

### albums

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| id | uuid | ULID |
| event_id | FK | |
| name | varchar(200) | クラス・組など。個人名は入れないよう画面で注意する |
| sort_order | integer | |

一意: `(event_id, name)`。

### photos

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| id | uuid | ULID。推測されにくいが、守るのは権限の確認 |
| album_id | FK | |
| number | integer | イベント内の写真番号。購入者との連絡に使う |
| event_id | FK | 番号の一意制約のための写し。`albums.event_id`と一致させる |
| original_filename | varchar(255) | 運営者だけに見せる。削除時に空にする |
| upload_key / original_key / delivery_key / preview_key / thumb_key | varchar(255) | NULL可。保存場所 |
| byte_size | bigint | 1以上 |
| width / height | integer | NULL可 |
| sha256 | bytea | NULL可。重複の警告に使う |
| taken_at | timestamptz | NULL可。原本のEXIFの撮影日時。時差の記録がなければ日本時間とみなす。運営者の画面だけに出し、配布する画像には残さない |
| processing_status | varchar(20) | `uploading` `queued` `processing` `ready` `rejected` `failed` |
| visibility | varchar(20) | `hidden` `visible` `deleted` |
| error_code | varchar(50) | NULL可 |
| attempts | smallint | 初期値0 |
| processing_started_at | timestamptz | NULL可。止まったジョブの検出に使う |
| deleted_at / files_purged_at | timestamptz | NULL可 |

- 一意: `(event_id, number)`
- `CHECK`: `visibility <> 'visible' OR processing_status = 'ready'`
- `CHECK`: `processing_status <> 'ready' OR files_purged_at IS NOT NULL OR (delivery_key, preview_key, thumb_keyがすべて非NULL)`
- 索引: `(album_id, visibility, number)`、`processing_status`
- 注文から参照されるため、削除しても行は残す。ファイルと`original_filename`を消す。

### deletion_requests

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| photo_id | FK | |
| contact | varchar(254) | NULL可。対応後の保管期間を過ぎたら消す |
| reason | text | 同上 |
| status | varchar(20) | `received` `done` `rejected` |
| handled_by_id | FK users | NULL可 |
| handled_at | timestamptz | NULL可 |

## 5. Access

### access_codes

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| event_id | FK | |
| code_hmac | bytea | 一意。HMAC-SHA256。コード本体は保存しない |
| key_version | smallint | HMACの鍵の交換に備える |
| label | varchar(100) | 「A組共通」など。個人名は入れない |
| expires_at | timestamptz | NULL可。空なら販売終了まで |
| revoked_at | timestamptz | NULL可 |
| replaced_by_id | FK access_codes | NULL可。再発行の先 |

コードは、数字の2〜9と、I・L・Oを除いた英大文字の計31文字から10桁（約49.5ビット）。照合前に大文字にそろえ、空白とハイフンを除く。

### access_code_albums

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| access_code_id | FK | `CASCADE` |
| album_id | FK | |

一意: `(access_code_id, album_id)`。コードとアルバムが同じイベントであることは、保存処理とテストで守る。

### access_attempts

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| ip_hmac / device_hmac | bytea | 生の値は保存しない |
| succeeded | boolean | |

索引: `(ip_hmac, created_at)`、`(device_hmac, created_at)`、`created_at`。24時間で消す。

## 6. Ordering

### orders

1つの注文は1つのイベントに限る。価格表と販売終了日がイベントごとに違うため。同じイベントなら、複数のコードで見られる写真を1つの注文にできる（兄弟など）。

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| number | varchar(20) | 一意。日付＋乱数。連番にしない |
| event_id | FK | |
| buyer_email | varchar(254) | NULL可。保管期間を過ぎたら消す |
| total | integer | 税込。`CHECK (total >= 50)` |
| tax_amount | integer | 総額に含まれる税額 |
| shipping_fee | integer | 段階1は0 |
| currency | char(3) | `JPY` |
| seller_name | varchar | 注文時点の控え |
| invoice_number | varchar(14) | NULL可。注文時点の控え |
| confirmation | jsonb | 最終確認で見せた条件の控え |
| payment_status | varchar(20) | `pending` `paid` `refund_pending` `refunded` `charged_back` `canceled` |
| fulfillment_status | varchar(20) | `unfulfilled` `fulfilled` `suspended` `revoked` |
| manual_hold | boolean | 運営者によるDLの停止 |
| attention_reason | varchar(50) | NULL可。要対応の理由 |
| paid_at / fulfilled_at | timestamptz | NULL可 |

- `CHECK`: `payment_status NOT IN ('pending','canceled') OR fulfillment_status = 'unfulfilled'`
- 索引: `(event_id, created_at)`、`buyer_email`、`payment_status`、`attention_reason`（非NULLのみ）
- 税額は税率ごとの合計から1回だけ端数処理する。明細ごとに丸めて足さない。

### order_items

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| order_id | FK | |
| photo_id | FK | |
| access_code_id | FK | NULL可。どのコードで買ったか。漏えい時の調査用 |
| product_id | FK | |
| product_name | varchar(100) | 注文時点の控え |
| photo_number | integer | 注文時点の控え |
| unit_price | integer | 注文時点の控え |
| tax_rate_bp | smallint | 注文時点の控え |
| quantity | smallint | DLは1 |
| line_total | integer | `CHECK (line_total = unit_price * quantity)` |

一意: `(order_id, photo_id, product_id)`。

### order_links

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| order_id | FK | |
| token_hash | bytea | 一意。SHA-256。元の値は256ビットの乱数 |
| revoked_at | timestamptz | NULL可 |

元資料では`orders`の1列だったが、別テーブルにした。メール送信の自動再試行では新しいトークンを足すだけにし、先に届いたリンクを無効にしないため。運営者が再送した時だけ、古いリンクをすべて失効させる。

## 7. Payment

### payments

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| order_id | FK | 一意（1注文に1つ） |
| provider | varchar(20) | `stripe` |
| checkout_session_id | varchar(255) | NULL可、一意 |
| payment_intent_id | varchar(255) | NULL可、一意 |
| idempotency_key | uuid | 一意。Checkoutの二重作成を防ぐ |
| status | varchar(20) | `creating` `open` `succeeded` `expired` `failed` |
| amount / currency | integer / char(3) | 請求した額 |
| livemode | boolean | テスト環境との混同を防ぐ |
| sync_version | integer | 初期値0。返金と異議申立てを反映するたびに1増やす。古い情報での上書きを防ぐ |
| expires_at / succeeded_at / last_synced_at | timestamptz | NULL可 |

### refunds

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| payment_id | FK | |
| provider_refund_id | varchar(255) | 一意 |
| amount | integer | 1以上 |
| status | varchar(20) | `pending` `requires_action` `succeeded` `failed` `canceled`（Stripeと同じ） |

### disputes

元資料にない追加。カードの異議申立てによる停止と再開に要る。

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| payment_id | FK | |
| provider_dispute_id | varchar(255) | 一意 |
| status | varchar(40) | Stripeの値をそのまま入れる |
| closed_at | timestamptz | NULL可 |

### webhook_events

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| provider_event_id | varchar(255) | 一意。重複をここで止める |
| type | varchar(100) | |
| object_id | varchar(255) | 取り直しに使う |
| livemode | boolean | |
| status | varchar(20) | `received` `processed` `ignored` `failed` |
| attempts | smallint | |
| processed_at | timestamptz | NULL可 |
| last_error | text | NULL可 |

本文は保存しない。処理のたびにStripeから取り直すため不要で、個人情報も増やさずに済む。

## 8. Delivery・記録

### download_grants

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| order_item_id | FK | 一意 |
| expires_at | timestamptz | 支払いの確認から`download_days`日 |
| max_count | smallint | 1以上 |
| used_count | smallint | `CHECK (used_count BETWEEN 0 AND max_count)` |
| revoked_at | timestamptz | NULL可。写真の削除など、1枚だけ止める時に使う |

### email_messages

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| order_id | FK | NULL可（運営者あて） |
| kind | varchar(20) | `order_paid` `link_resent` `refunded` `operator_alert` |
| to_email | varchar(254) | NULL可。`orders.buyer_email`と同時に消す |
| status | varchar(20) | `queued` `sent` `failed` |
| attempts | smallint | |
| last_error | text | NULL可 |

一意: `order_id` ただし `kind = 'order_paid'`。本文とリンクは保存しない。

### audit_logs

| 列 | 型 | 制約・説明 |
| --- | --- | --- |
| actor_type | varchar(20) | `operator` `buyer` `system` |
| actor_user_id | FK users | NULL可 |
| action | varchar(50) | 原本の閲覧、DL、コードの発行・失効、宛先訂正、停止・再開、削除、権限変更など |
| target_type / target_id | varchar(50) | |
| ip | inet | NULL可 |
| detail | jsonb | コード、トークン、署名URLは入れない |

索引: `(target_type, target_id, created_at)`、`created_at`。画面からは変更・削除できない。

## 9. 保管期間の案

法令に関わる期間は、公開前に専門家へ確認する。

| データ | 期間の案 |
| --- | --- |
| 写真のファイル | `purge_after`まで。未確定の支払いか有効なDL権が残る間は待つ |
| 注文・支払い・返金 | 注文日から8年3か月（根拠は[research.md](research.md)の5）。**専門家の確認が済むまで、自動では消さない** |
| 購入者のメールアドレス | DL期限の後1年。DL権ができないまま終わった注文（未払いなど）は、注文日の後1年 |
| 削除依頼の連絡先と理由 | 対応の後1年 |
| 操作記録 | 1年 |
| コードの試行 | 24時間 |
| Webhookの記録 | 90日 |
| セッション（コード、カート、注文を開く権限） | 最後に変わってから30日 |

写真は`workflows.purge_event`、注文以外の記録は`photosales/retention.py`が1日1回消す。注文の行は消さず、メールアドレスだけを空にする。

## 10. 後の段階で足すもの

どれも既存の列の意味を変えずに足せる。

| 機能 | 変更 |
| --- | --- |
| カメラマンの役割 | `users.role`、`event_members(event_id, user_id)` |
| まとめDL | `download_archives(order_id, key, status, expires_at)` |
| 返金の操作画面 | `refunds`に申請者と理由 |
| プリント注文 | `products.kind = 'print'`とサイズ、配送先、発送の状態 |
| コンビニ決済・PayPay | `payments.method`、入金待ちの状態 |
