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
uv sync
uv run python manage.py migrate
uv run python manage.py seed_demo      # 見本データ。運営者とアクセスコードが表示される
uv run python manage.py runserver
uv run python manage.py procrastinate worker   # 画像処理とメール（var/mail に出る）
uv run python -m pytest
```

`PS_DB` でDB名を変えると、試験や複数のサーバーを並行して動かせる。画面の確認は `node tools/shot.mjs 手順.json 出力先`（はみ出しとCSP違反も報告する）。
