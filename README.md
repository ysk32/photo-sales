# photo-sales

> **開発中。実際の販売での運用は、まだ確かめていない。** Stripeとの実通信もスマートフォンの実機も未確認で、詳しくは[まだ確かめていないこと](#まだ確かめていないこと)にある。
>
> 同梱している規約・プライバシーポリシー・特定商取引法の表記・返金条件は、書き始めるためのひな形で、**法律の専門家の確認を受けていない**。そのまま公開せず、自分の事業に合わせて直し、専門家の確認を受けてから使う。

学校・園、イベント、フォトスタジオ向けの、限定公開型の写真販売システム。購入者はアクセスコードで許可されたアルバムだけを見て、写真を選び、カードで支払ってダウンロードする。

Python 3.12以上 / Django 6.1 / PostgreSQL / S3互換ストレージ / Stripe Checkout。ライセンスは [MIT](LICENSE)。同梱しているJavaScriptのライセンスは [static/vendor](static/vendor/README.md)。脆弱性の知らせ方は [SECURITY.md](SECURITY.md)。

設計: [アーキテクチャ](docs/architecture.md) / [画面一覧](docs/screens.md) / [テーブル定義](docs/database.md) / [状態遷移](docs/state-transitions.md)

## 手元で動かす

DockerとuvとPythonが要る。

```sh
docker compose up -d                  # PostgreSQLとS3互換サーバー
cp .env.example .env
set -a; . ./.env; set +a              # PS_DEBUG=1 など。新しいターミナルごとに行う
uv sync
uv run python manage.py migrate
uv run python manage.py createcachetable
uv run python manage.py seed_demo     # 見本データ。運営者とアクセスコードが表示される
uv run python manage.py runserver
uv run python manage.py procrastinate worker   # 別のターミナルで。画像処理、メール、定期処理
```

- `PS_DEBUG=1` を付けた時だけ、固定の鍵、模擬の決済、見本データを使える。付けなければ本番として動き、足りない設定を示して起動を止める。
- 購入者の画面は `http://127.0.0.1:8000/`、管理画面は `/admin/`。メールは `var/mail` にファイルで出る。
- 試験は `uv run python -m pytest`。開発用の設定を自動で使うので、`PS_DEBUG` は要らない。

## 本番に要る環境変数

| 変数 | 内容 |
| --- | --- |
| `PS_SECRET_KEY` | Djangoの秘密の鍵。32文字以上の乱数 |
| `PS_ACCESS_CODE_KEY` | アクセスコードを照合する鍵。変えると、発行済みのコードがすべて使えなくなる。32文字以上 |
| `PS_MFA_KEY` | 二要素認証の秘密の値を暗号化する鍵。変えると、全員が登録し直しになる。32文字以上 |
| `PS_ALLOWED_HOSTS` | 公開するホスト名。複数ならカンマで区切る |
| `PS_SITE_URL` | メールと支払い後の戻り先に使うURL。`https://` から書く |
| `PS_DB_PASSWORD` | PostgreSQLのパスワード |
| `PS_S3_ENDPOINT` / `PS_S3_ACCESS_KEY` / `PS_S3_SECRET_KEY` | 保存先のURLと鍵 |
| `PS_STRIPE_API_KEY` / `PS_STRIPE_WEBHOOK_SECRET` | Stripeのキーと、Webhookの署名の秘密の値 |
| `PS_SMTP_HOST` / `PS_FROM_EMAIL` | メールの送信サーバーと差出人 |

必要に応じて設定するもの:

| 変数 | 初期値 | 内容 |
| --- | --- | --- |
| `PS_STRIPE_LIVEMODE` | `0` | 本番のStripeでは必ず `1`。`PS_STRIPE_API_KEY` の種類と食い違う時は、起動を止める |
| `PS_TRUSTED_PROXY_COUNT` | `0` | 前段のプロキシの数。HTTPSをプロキシで終える時は必ず設定する |
| `PS_DB` / `PS_DB_USER` / `PS_DB_HOST` / `PS_DB_PORT` | `photosales` / `photosales` / `127.0.0.1` / `5432` | DBの接続先 |
| `PS_S3_BUCKET` / `PS_S3_REGION` / `PS_S3_ADDRESSING_STYLE` | `photosales` / `us-east-1` / `path` | バケット |
| `PS_S3_PUBLIC_ENDPOINT` | `PS_S3_ENDPOINT` と同じ | ブラウザから見える保存先のURL |
| `PS_SMTP_PORT` / `PS_SMTP_USER` / `PS_SMTP_PASSWORD` | `587` / 空 / 空 | STARTTLSで送る |
| `PS_STORAGE_LIMIT_GB` | `0` | 保存先の容量の上限（GB）。1日1回使用量を数え、80%と95%を超えた時に運営者へメールで知らせる。`0` なら使用量だけを管理画面に出し、知らせない |
| `PS_CSRF_TRUSTED_ORIGINS` / `PS_SSL_REDIRECT` / `PS_STATIC_ROOT` | 空 / `1` / `staticfiles` | |

短い鍵、使い回した鍵、`http://` の `PS_SITE_URL` でも、起動を止める。

鍵は `python -c "import secrets; print(secrets.token_urlsafe(48))"` で1つずつ別に作り、DBのバックアップとは別の場所に控える。

## 本番で動かす

1. 非公開のバケットを作り、サイトのURLからの `GET` と `PUT` をCORSで許す。**バージョニング（消したファイルの控えを残す機能）は無効にする。** 有効だと、削除依頼や保存期限で消した写真が、バケットの中に残り続ける。
2. `migrate`、`createcachetable`、`collectstatic`、`createsuperuser` を実行する。
3. `config.wsgi:application` をWSGIサーバー（gunicornなど。同梱していない）で動かし、`staticfiles` を `/static/` で配る。
4. ワーカー（`manage.py procrastinate worker`）を常に動かす。止まると、画像処理、メール、支払いの照合、期限を過ぎた写真の削除がすべて止まる。
5. Stripeに `https://（ホスト名）/webhooks/stripe` を登録する。購読する種類は[状態遷移](docs/state-transitions.md)の7。

**ワーカーには日本語フォントが要る。** ないと、見本に焼き込む透かしの日本語が □ になる。Debian・Ubuntuなら `apt install fonts-noto-cjk`。

**DBの接続は、トランザクション単位で使い回さない**（PgBouncerの `transaction` モードなど）。注文の順番を付けるロックと、ジョブの通知が効かなくなる。

**WebサーバーのPythonのポートを、外から直接開けるようにしない。** 必ず前段のプロキシを通し、プロキシでは `X-Forwarded-Proto` を上書きする。直接開けると、`X-Forwarded-For` を書き換えて、コードやログインの試行の制限を逃れられる。

**DBが別のサーバーにある時は、通信を暗号化する。** 環境変数 `PGSSLMODE=verify-full` と `PGSSLROOTCERT` をWebとワーカーの両方に設定する（PostgreSQLの標準の変数で、そのまま効く）。

### アクセスログの注意

注文リンク（`/o/…`）を知っている人は、だれでも写真を保存できる。アプリのログは伏せてあるが、前段のWebサーバーとWSGIサーバーのアクセスログにはそのまま残るので、記録しないようにする。

nginxの例（`http` の中）:

```nginx
map $request_uri $keep_log {
    ~^/o/   0;
    default 1;
}
access_log /var/log/nginx/access.log combined if=$keep_log;
```

gunicornのアクセスログは初期設定では出ない。`--access-logfile` を使うなら、`--access-logformat` から `%(r)s`・`%(U)s`・`%(f)s` を外す。CDNや監視サービスの記録にも、同じ注意が要る。

## 自動で消すもの

イベントの「写真の保存期限」を過ぎると、ダウンロードの期限が残っていないことを確かめて、写真のファイルを原本も含めてすべて消す。元に戻せないので、原本は別に保管する。販売を始めないまま（準備中のまま）期限を過ぎたイベントも同じように消す。記録の保管期間は[テーブル定義](docs/database.md)の9。注文の記録は、法令上の期間を専門家に確認するまで自動では消さない。

## まだ確かめていないこと

- Stripeとの実際の通信。手元の模擬の決済でだけ確かめた。
- スマートフォンの実機。
- 規約などのひな形、特定商取引法の表示、保管期間などの法令への適合。公開前に専門家の確認を受ける。
