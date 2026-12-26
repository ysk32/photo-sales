# 写真販売システム（OSS）

学校・イベント向けの限定公開型の写真販売。Django 6.1 / PostgreSQL / S3互換ストレージ / Stripe Checkout。MIT。
画面・文書・コメント・コミットの説明は日本語。

## 守ること

- ほかの案件のコード・仕様・画像は持ち込まない。見本の画像に実在の人物を使わない（`photosales/devtools/scenes.py` のイラストを使う）。PHPは使わない。
- 設計は `docs/` が正。`screens.md`（画面 B01〜B10・L01〜L04・A01〜A16）、`state-transitions.md`、`database.md`、`architecture.md`。設計を変えたら文書も直す。
- 写真を出す時は必ず `access.services.get_scope(request).photos()` か、注文の権限（`ordering.links.order_for_request`）を通す。範囲外・非公開・削除済み・他人の注文はすべて404。
- 状態は `core.transitions.move()` か `photosales/workflows.py` の関数で変える。直接代入しない。注文→写真の順でロックする。
- 価格と総額はサーバーで計算する（`ordering.cart`）。支払い後の戻り先のURLの値は信用しない。
- コード、リンクのトークン、署名URLを、ログ・操作記録・画面（発行した時を除く）に出さない。
- CSPは `'self'` だけ。インラインの `<script>`・`<style>`・`style=""`・`onclick` は動かない。JSは `static/js/`、CSSは `static/css/` に置く。htmxは `includeIndicatorStyles:false, allowEval:false`、Alpineはcsp版（式は `Alpine.data` のプロパティ名だけ）。

## 構成

| 場所 | 内容 |
| --- | --- |
| `photosales/{catalog,access,ordering,payment,delivery,imaging}` | 業務。依存の向きは docs/architecture.md 4 |
| `photosales/workflows.py` | モジュールをまたぐ処理（注文、履行、返金、削除、公開） |
| `photosales/storefront` | 購入者の画面。`views_browse.py`（B01〜B05・L01〜L04）、`views_purchase.py`（B06〜B10） |
| `photosales/backoffice` | 運営者の画面。`site.py`（管理画面の土台・A02）、`urls_tools.py`（専用画面 A05・A08） |
| `photosales/devtools` | 手元用。模擬の決済、見本データ |
| `templates/`、`static/css/app.css` | 共通の部品（帯 `.band`、番号札 `.tag`、`.btn`、`.dock`、`.facts` など） |

## 動かし方

```sh
docker compose up -d          # PostgreSQLとS3互換サーバー
export PS_DEBUG=1             # 付けないと本番の設定になり、足りない値を示して止まる
uv sync
uv run python manage.py migrate
uv run python manage.py createcachetable
uv run python manage.py seed_demo      # 見本データ。運営者とアクセスコードが表示される
uv run python manage.py runserver
uv run python manage.py procrastinate worker   # 画像処理とメール（var/mail に出る）
uv run python -m pytest
```

`PS_DB` でDB名を変えると、試験や複数のサーバーを並行して動かせる。画面の確認は `node tools/shot.mjs 手順.json 出力先`（はみ出しとCSP違反も報告する）。

試験は速くするため、ファイルごとに `PS_DB` を変えて並行に回せる。模擬の決済・メールは `config/settings_test.py` が選ぶ。本番の環境変数は README.md。

## 画面を作る時の進め方（検証ループ）

1. 画面をまとまりに分け、担当ファイルが重ならないように `.claude/agents/screen-builder.md` に任せる。共通部分（models、workflows、settings、app.css）は、まとめ役だけが直す。
2. 作った人とは別に `screen-verifier.md`（操作と見た目）と `security-verifier.md`（権限・決済・個人情報）が、動く画面で確かめる。検証役はコードを直さない。
3. 指摘は `fixer.md` に渡す。再現してから直し、試験を足す。担当を決められない種類の問題（例: 保存期限の処理）は、専任の役を新しく作る。
4. 「止める」「直す」の指摘がなくなるまで2〜3を繰り返す。同時に動かす役ごとに `PS_DB`・`PS_S3_BUCKET`・ポートを分ける。

## 状態（2026-12-26）

- 実装済み: B01〜B10、L01〜L04、A01〜A16、メール4種、画像処理、撮影日時の取り込み、保存期限の自動削除（準備中のイベントも含む）、返金・異議申立ての日次の照合、保存先の容量の確認と通知。3回の検証ループを終え、「止める」指摘は残っていない。
- 公開前のセキュリティ点検で見つけた7点を直した。戻らないことは `tests/test_hardening.py` が確かめる。
- UIレビューの残り8点は「8番（画像のブラウザ保存）以外」を入れた。内訳と理由は docs/screens.md。
- まだ確かめていない: Stripeとの実通信（テスト用APIキーが要る）、iPhone・Androidの実機、LINE等の中のブラウザ、読み上げソフト、紙への印刷。
- 未実装: Webhookの滞留とジョブの失敗のメール通知（A02には出る）、漏えい時の対応手順、英語のREADME、CI。
- 公開前に専門家の確認が要る: 記録の保管期間、特定商取引法・規約・プライバシーポリシーのひな形（`photosales/backoffice/legal_templates/`）。

## はまりやすい点

- Django 6.1のメール設定は `MAILERS`。S3は `signature_version: "s3v4"` が必須。Stripeは `allowed_payment_method_types`。
- 一覧の絞り込みは `backoffice/filters.py` を使う。標準の `RelatedOnlyFieldListFilter` は候補が1つだと消え、別のイベントの行が混ざる。
- 返金の照合（`workflows.reconcile_reversals`）は、手元の記録と違う時だけ取り直す。毎回取り直すと、運営者が解消した要対応（一部返金など）が翌日また立つ。
- ジョブを足したら `backoffice/names.py` に日本語名を足す。
- 試行の制限を数える時は `core.net.rate_limit_ip`、記録には `client_ip` を使う（IPv6は1回線に多数のIPがあるため）。
- 標準のセッションに戻さない（`core/sessions.py`）。複数のタブが同時に保存すると、互いの変更が消える。
- 支払い画面から「戻る」で壊れないよう、入力エラーはPOSTの応答で出さず、GETへ転送する。
- 日本語のファイル名を確かめる時は `LC_ALL=C.UTF-8` を付けてブラウザを動かす。付けないと `download` になる。
- 開発用のSeaweedFSは `-volume.max` が小さいと、バケットが増えた時に書き込みが500になる。
