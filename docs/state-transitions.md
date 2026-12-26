# 状態遷移（段階1・削った形）

テーブルと列は [database.md](database.md) を参照。表にない移り方はエラーにする。

## 1. イベント（events.status）

```mermaid
stateDiagram-v2
  [*] --> draft
  draft --> published: 公開
  published --> draft: 公開の取り消し（注文がない時だけ）
  published --> closed: 販売終了日を過ぎた・手動で終了
  closed --> published: 終了日を延ばして再開
  closed --> purging: 保存期限を過ぎた
  draft --> purging: 販売しないまま保存期限を過ぎた
  purging --> purged: 全ファイルの削除を確認
  purged --> [*]
```

| 規則 | 内容 |
| --- | --- |
| 公開の条件 | 公開中の写真が1枚以上、有効なDL商品、公開ページの必須項目がそろっている |
| 販売できる時 | `published`かつ`now < sales_end_at`。定期処理の遅れに左右されないよう、毎回時刻も見る |
| `closed`での閲覧 | コードでの閲覧も止める。購入者は注文リンクからDLできる |
| `purging`に入る条件 | `purge_after`を過ぎ、`pending`の注文がなく、有効なDL権が残っていない。販売中のまま過ぎた時は、先に`closed`にする。`draft`のまま過ぎた時は、そのまま`purging`にする |

`purging`の処理（`workflows.purge_event`）:

- 有効なDL権とは、支払い済みか返金の処理中の注文で、取り消されておらず、期限内のもの。回数を使い切っていても、運営者が戻せるので残っているとみなす。
- 支払い済みで写真をまだ渡せていない注文（金額不一致など）は、要対応が解消されるまで待つ。
- 写真を`deleted`にして元のファイル名を消し、アップロード・原本・派生ファイルをすべて消す。写真の行（番号と注文とのつながり）は残す。
- 保存先に、そのイベントのファイルが1つも残っていないことを確かめてから`purged`にする。残っていれば`purging`のままにし、次の回で続きから進める。いったん始めたら、期限を延ばしても最後まで進める。
- `draft`のまま期限を過ぎたイベントも、同じ条件で消す。使わなかった子どもの写真を、忘れられたまま残さないため。期限の7日前からA02に出す。

## 2. 写真

処理と公開は別の軸で持つ。

### 処理（photos.processing_status）

```mermaid
stateDiagram-v2
  [*] --> uploading: 署名URLを発行
  uploading --> queued: 送信完了を確認
  uploading --> [*]: 24時間届かなければ行ごと削除
  queued --> processing: ワーカーが開始
  processing --> ready: 3つのファイルを作成
  processing --> rejected: 形式・大きさ・画素数が対象外
  processing --> queued: 一時的な失敗（3回まで）
  processing --> failed: 3回失敗
  failed --> queued: 運営者が再処理
  ready --> queued: 透かしの変更などで再処理（非公開の時だけ）
  rejected --> [*]
```

- ワーカーは先に`upload_key`から非公開の`original_key`へ写し、**写した方**を検査する。署名URLが有効な間に、検査後のファイルを差し替えられるのを防ぐ。
- 届いた大きさが宣言と違う時は、`uploading`のまま理由（`size_mismatch`）を付け、同じ行・同じ番号で送り直す。
- `processing`のまま15分たったら`queued`に戻す。出力先は処理のたびに変え、最後にDBをまとめて切り替えるので、二重に動いても壊れない。

### 公開（photos.visibility）

```mermaid
stateDiagram-v2
  [*] --> hidden
  hidden --> visible: 公開（readyの時だけ）
  visible --> hidden: 非公開
  hidden --> deleted: 削除
  visible --> deleted: 削除
  deleted --> [*]
```

| 値 | コードでの閲覧 | 新しい購入 | 購入済みのDL |
| --- | --- | --- | --- |
| `visible` | できる | できる | できる |
| `hidden` | できない | できない | できる |
| `deleted` | できない | できない | できない |

`deleted`にした時の処理:

1. 同じトランザクションで、その写真の`download_grants.revoked_at`を入れ、ファイル削除のジョブを登録する。
2. DL期限内の注文があれば`attention_reason = 'photo_deleted'`にし、返金するかを運営者が決める。
3. ファイルを消したら`files_purged_at`を入れる。発行済みの署名URLは最長5分残るが、ファイルが消えた時点で使えなくなる。

## 3. アクセスコード

状態の列は持たず、次をすべて満たす時だけ有効とする。

`revoked_at`が空 かつ 期限内 かつ イベントが販売できる状態

セッションにはコードのID（複数可）だけを置き、要求のたびに確認する。失効は次の要求から効く。再発行は「新しいコードの作成」と「古いコードの失効」を1つのトランザクションで行う。

## 4. 支払い（payments.status）

```mermaid
stateDiagram-v2
  [*] --> creating: 注文と一緒に作成
  creating --> open: Checkoutを作成
  creating --> failed: 作成できなかった
  creating --> succeeded: openの保存より先にpaidを確認
  creating --> expired: openの保存より先にexpiredを確認
  open --> succeeded: Stripeでpaidを確認
  open --> expired: Stripeでexpiredを確認
```

- Checkoutの有効期限は約30分にする（Stripeの下限が30分なので、少し余裕を足す）。
- `expired`は、自分の時計ではなくStripeから取った状態で決める。
- Checkoutを作った直後、`checkout_session_id`を保存する前に通知が届くことがある。その場合は注文番号（`client_reference_id`）で支払いを探し、`creating`から直接`succeeded`か`expired`へ移す。
- `creating`のまま1時間たったら`failed`にする。URLを購入者に渡していないので、支払われることはない。

## 5. 注文

### 支払状態（orders.payment_status）

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> paid: 支払いを確認
  pending --> canceled: Checkoutの期限切れ・作成失敗
  paid --> refund_pending: 全額返金を受付
  paid --> refunded: 全額返金が完了
  refund_pending --> refunded: 返金が完了
  refund_pending --> paid: 返金が失敗・取消
  paid --> charged_back: 異議申立てで敗れた
  refund_pending --> charged_back: 異議申立てで敗れた
```

### 履行状態（orders.fulfillment_status）

```mermaid
stateDiagram-v2
  [*] --> unfulfilled
  unfulfilled --> fulfilled: DL権を作成
  fulfilled --> suspended: 停止の理由が1つ以上
  suspended --> fulfilled: 停止の理由がすべて消えた
  fulfilled --> revoked: 返金完了・異議申立てで敗れた
  suspended --> revoked: 返金完了・異議申立てで敗れた
  unfulfilled --> revoked: 履行前に返金完了・異議申立てで敗れた
```

停止の理由は次の3つ。毎回この3つから計算し直すので、重なっていても、1つの解決だけで再開することはない。

1. `payment_status = 'refund_pending'`
2. 終わっていない異議申立てがある
3. `manual_hold = true`

### 組み合わせ

| payment_status | 取りうる fulfillment_status |
| --- | --- |
| `pending` / `canceled` | `unfulfilled` |
| `paid` | `fulfilled`、`suspended`。金額不一致などの要対応では`unfulfilled` |
| `refund_pending` | `suspended`。履行前なら`unfulfilled` |
| `refunded` / `charged_back` | `revoked` |

### DLできる条件

次をすべて満たす時だけ署名URLを出す。

- `payment_status = 'paid'` かつ `fulfillment_status = 'fulfilled'`
- DL権が取り消されておらず、期限内で、`used_count < max_count`
- 写真が`deleted`ではない

回数は`used_count < max_count`を条件にした1つのUPDATEで増やし、更新できた時だけURLを出す。同時に押されても上限を超えない。

## 6. 注文の確定から履行まで

### 注文の作成

1. カートをサーバーで計算し直す。B07で見せた総額と違えば、作らずに出し直す。
2. 注文・明細・支払い（`creating`）を1つのトランザクションで保存する。
3. `idempotency_key`を付けてCheckoutを作り、`open`にして転送する。Stripeへの通信中は行のロックを持たない。

複数のタブから同時に送られても支払える注文が1つだけになるよう、1〜3をセッションとイベントごとのアドバイザリーロックで順番に進める。ロックの中で、前の注文を保存済みのセッションから読み直す。セッションは、同時に保存しても互いの変更を消さない（`core.sessions`）。

同じセッションに`open`の注文が残っていたら、先にそのCheckoutを期限切れにする。すでに支払い済みで失敗したら、新しい注文は作らず、支払い済みの注文を表示する。Stripeが期限切れを断り、まだ支払える状態なら、二重払いを防ぐため新しい注文を作らない。

Stripeの明細は100行までなので、101枚以上の注文は、商品と単価ごとに枚数でまとめて送る。注文の明細は写真ごとに残す。

### 履行（1つの処理）

Webhook、支払い後の戻り先、定期の照合は、すべてこの処理を呼ぶ。

```text
settle_payment(checkout_session_id):
  session = Stripeから取り直す
  トランザクション:
    checkout_session_id で支払いを探す。なければ注文番号で探す
    order, payment = 注文行をロックして読む
    payment.checkout_session_id が空なら記録する
    payment.status が succeeded・expired・failed なら何もせず終了
    session.status が expired → payment=expired, order=canceled で終了
    session.payment_status が paid でない → 何もせず終了
    payment=succeeded, order=paid, paid_at を記録
    金額・通貨・注文番号・livemode のどれかが違う
      → attention_reason='payment_mismatch' にして終了（履行しない）
    明細ごとに download_grants を作る
      （写真が deleted なら取り消し済みで作り、attention_reason='photo_deleted'）
    order=fulfilled
    M01 の送信ジョブを登録
  コミット
```

ジョブはDBと同じ接続で登録するので、注文の確定とメールの登録は、両方起きるか両方起きないかのどちらかになる。

### 順序の入れ替わりと重複

| 起きること | 結果 |
| --- | --- |
| 同じWebhookが2回届く | `provider_event_id`の一意制約で2回目は保存されず、2xxを返す |
| 戻り先とWebhookが同時に動く | 注文行のロックで順番になり、後の方は何もしない |
| 返金・異議申立ての通知が支払いの通知より先に届く | `payment_intent_id`をまだ知らないので、StripeのCheckout Session一覧を`payment_intent`で検索してセッションを求める。先に`settle_payment`を呼んでから反映する |
| セッションIDの保存より先に通知が届く | 注文番号で支払いを探す（4を参照） |
| 返金の取り直しが同時に動く | `sync_version`で古い情報の書き込みを防ぐ（7を参照） |
| Webhookが届かない | 定期の照合（10分ごと）が`open`の支払いをStripeで確認する |
| 販売終了の直前に注文 | Checkoutの期限までは支払いを受け、履行する |

## 7. 返金と異議申立て

段階1では運営者がStripeの画面で返金する。通知を受けたら、支払いに付く返金と異議申立てをすべて取り直して、状態を計算する。

取り直しが重なると、古い情報が新しい状態を上書きすることがある（試作で再現）。次の順で防ぐ。

1. `payments.sync_version`を読んでから、Stripeから取り直す。
2. 注文行をロックし、`sync_version`が1と同じか確かめる。違えば書き込まずに1へ戻る。5回続けて違えば、ジョブの再試行に任せる。
3. 状態を書き込み、`sync_version`を1増やす。

| Stripe側 | 注文への反映 |
| --- | --- |
| 全額の返金が`pending`・`requires_action` | `refund_pending`、DLを停止 |
| 全額の返金が`succeeded` | `refunded`、`revoked`、M03を送る |
| 返金が`failed`・`canceled` | `paid`に戻し、`manual_hold = true`と`attention_reason = 'refund_failed'`。再開は運営者が決める |
| `refunded`になった後で返金が`failed`・`canceled` | `refunded`・`revoked`のままDLは戻さず、`attention_reason = 'refund_failed'`で運営者に知らせる。返金の失敗は最長30日後に分かることがある（[Stripeの説明](https://docs.stripe.com/refunds)） |
| 一部だけの返金 | 記録して`attention_reason = 'partial_refund'`。`paid`のままDLを続ける（段階1は一部返金に非対応） |
| 異議申立ての開始 | `suspended`、`attention_reason = 'dispute'` |
| 異議申立てで勝った・取り下げ | 停止の理由を計算し直す |
| 異議申立てで敗れた | `charged_back`、`revoked` |

「全額」は、`succeeded`・`pending`・`requires_action`の返金の合計が支払額に達した時とし、全部が`succeeded`になった時に`refunded`とする。

購読するイベント: `checkout.session.completed`、`checkout.session.expired`、`refund.created`、`refund.updated`、`refund.failed`、`charge.dispute.created`、`charge.dispute.updated`、`charge.dispute.closed`。

## 8. そのほか

| 対象 | 移り方 |
| --- | --- |
| Webhook | `received` → `processed` / `ignored` / `failed`。`failed`は自動か手動で`received`に戻す |
| メール | `queued` → `sent` / `failed`。宛先が注文の今の宛先と違うメールは、リンクを作らず`failed`にして理由を残す。リンクを再送した時は、まだ送っていない古いメールも`failed`にする。`failed`は手動で`queued`に戻す。`sent`は送信サーバーが受け取ったことを示し、届いたことは示さない。送信直後にワーカーが落ちると、再開時に同じメールがもう一度届くことがある（注文とDL権は増えない） |
| 削除依頼 | `received` → `done` / `rejected`。写真を消すか非公開にしたら`done`。受け付けたらM04で運営者に知らせる |
| 運営者への通知（M04） | 登録から3分後に送り、その間に起きたことは1通にまとめる。件数は送る時に数える |

## 9. 定期処理

| 間隔 | 処理 |
| --- | --- |
| 10分 | 未払いの注文をStripeと照合（`reconcile_open_payments`。`creating`のまま1時間たった支払いも終わらせる）。止まった写真処理を再登録（`requeue_stuck_photos`。3回続けて止まったら`failed`）。ワーカーが落ちて「実行中」のまま残ったジョブを、メール送信も含めてすべて再登録し、残ったWebhookも再登録（`requeue_stalled_jobs`） |
| 1時間 | 販売終了を過ぎたイベントを`closed`にする。届かなかったアップロードを消す |
| 1日 | 保存期限の処理（`purge_expired_events`、3:10）。保管期間を過ぎた記録と、期限の切れたセッションの削除（`purge_old_records`、3:40）。返金と異議申立ての照合（`reconcile_reversals`、4:10）。保存先の容量の確認（`check_storage_usage`、4:40） |

- procrastinateは、落ちたワーカーのジョブを自動では再開しない。生存の記録が2分途切れたワーカーのジョブを戻す。10回始めても終わらないジョブは`failed`にする。
- 返金と異議申立ての照合は、直近30日にStripeで始まったものと、手元でまだ終わっていないものを対象にし、手元の記録と違う注文だけを取り直す。違いがない注文には触らないので、運営者が解消した要対応がまた立つことはない。
- 容量の確認は、保存先にある全ファイル（原本・配布用・見本・送信途中）の大きさを数える。`PS_STORAGE_LIMIT_GB`の80%と95%を超えた時に、それぞれ1回だけM04で知らせる。下回った後にまた超えれば、もう一度知らせる。
- Webhookは、`received`か`failed`のまま10分たち、待っているジョブがないものを戻す。3日を過ぎたものと20回試したものは、運営者が管理画面でやり直す。

## 10. 必ず書くテスト

1. 別のアルバム・別のイベント・失効したコードで、一覧、拡大、画像URL、カート追加のすべてが拒否される。
2. `settle_payment`を同時に10回呼んでも、DL権とM01は1組だけ。
3. 金額・通貨・livemodeが違う支払いでは履行しない。
4. 残り1回のDLを同時に2回押しても、URLは1つだけ出る。
5. 返金の受付と異議申立てが重なり、片方だけ解決してもDLは再開しない。
6. 返金の通知が先に届いても、最後は`refunded`・`revoked`になる。
7. 写真を削除すると、購入済みでもDLできず、注文が要対応になる。
8. 有効なDL権が残るイベントは自動削除されない。
9. 配布用・見本・サムネイルに位置情報が残っていない。
10. 表にない状態の移り方はエラーになる。
11. 返金の取り直しが重なっても、古い情報で新しい状態を上書きしない。
12. セッションIDの保存より先に支払いの通知が届いても、一度だけ履行する。
13. 送信中にワーカーが落ちたメールが、定期処理の後に送られる。
