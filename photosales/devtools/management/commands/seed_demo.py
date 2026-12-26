from datetime import timedelta

import pyvips
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from photosales import workflows
from photosales.access.services import issue_code
from photosales.accounts.models import User
from photosales.catalog.models import Album, Event, Photo, PriceList, Product
from photosales.core import storage
from photosales.core.models import SiteSettings
from photosales.devtools.scenes import scene
from photosales.imaging.services import process_photo


def ensure_bucket():
    client = storage.internal()
    name = settings.S3_OPTIONS["bucket_name"]
    if name not in [b["Name"] for b in client.list_buckets()["Buckets"]]:
        client.create_bucket(Bucket=name)
    client.put_bucket_cors(
        Bucket=name,
        CORSConfiguration={"CORSRules": [{
            "AllowedOrigins": ["*"], "AllowedMethods": ["GET", "PUT"], "AllowedHeaders": ["*"],
            "ExposeHeaders": ["ETag"],
        }]},
    )


def make_photo(album, number, *, kind="yard", process=True):
    pyvips.operation_block_set("VipsForeignLoadSvg", False)
    image = pyvips.Image.svgload_buffer(scene(number, kind=kind).encode()).flatten(background=255)
    data = image.jpegsave_buffer(Q=88)
    photo = Photo(album=album, event=album.event, number=number, original_filename=f"DSC_{number:05}.JPG",
                  byte_size=len(data), processing_status="queued")
    photo.upload_key = f"upload/{album.event_id}/{photo.pk}"
    storage.write(photo.upload_key, data)
    photo.save()
    if process:
        process_photo(photo.pk)
        photo.refresh_from_db()
    return photo


class Command(BaseCommand):
    help = "手元用の見本データを作る。写真はすべてイラスト。"

    def add_arguments(self, parser):
        parser.add_argument("--photos", type=int, default=40)

    def handle(self, *, photos, **options):
        if not settings.DEBUG:
            raise CommandError("DEBUGの時だけ使えます")
        ensure_bucket()
        site = SiteSettings.load()
        site.seller_name, site.representative = "あおぞら写真館", "見本 太郎"
        site.address, site.phone = "東京都見本区見本1-2-3", "03-0000-0000"
        site.email = "contact@example.com"
        site.about_text = "学校やイベントで撮影した写真を、アクセスコードをお持ちの方だけに販売しています。\n\n写真のダウンロード版は1枚330円（税込）です。\n\n■ ご購入の流れ\n1. お配りした用紙のQRを読み取るか、アクセスコードを入れて、写真を開きます。\n2. ほしい写真を選び、カートで枚数と合計を確かめます。\n3. メールアドレスを入れて、注文を確定します。\n4. クレジットカードでお支払いください。お支払いの画面はStripe（決済代行会社）が表示します。\n5. お支払いを確認するとすぐに、メールで注文ページのリンクをお送りします。リンクから30日間、写真を保存できます。\n\n（見本の文面です）"
        site.tokushoho_text = "販売業者、所在地、連絡先は、このページの上に表示しています。\n\n（見本の文面です）"
        site.privacy_text = "写真の削除・非公開のご依頼は contact@example.com で受け付けます。販売の終了後もご依頼いただけます。\n\n（見本の文面です）"
        site.terms_text = "購入した写真は、個人で楽しむ範囲でご利用ください。\n\n（見本の文面です）"
        site.refund_policy_text = "ダウンロード商品のため、お客様の都合による返品・返金はできません。写真に不具合がある時は、期限内にお問い合わせください。"
        site.save()
        if not User.objects.filter(email="admin@example.com").exists():
            User.objects.create_superuser("admin@example.com", "demo-password-123", display_name="運営担当")
        prices, _ = PriceList.objects.get_or_create(name="標準")
        Product.objects.get_or_create(price_list=prices, kind="download", is_active=True, defaults={"price": 330})
        end = (timezone.localtime() + timedelta(days=21)).replace(hour=23, minute=59, second=0, microsecond=0)
        event = Event.objects.create(
            name="秋の運動会", price_list=prices, sales_end_at=end, purge_after=end + timedelta(days=60),
            shot_on=timezone.localdate() - timedelta(days=10),
        )
        number, albums = 0, []
        for order, (name, share) in enumerate([("1年生", .6), ("2年生", .25), ("開会式", .15)]):
            album = Album.objects.create(event=event, name=name, sort_order=order)
            albums.append(album)
            for _ in range(max(2, int(photos * share))):
                number += 1
                photo = make_photo(album, number, kind="hall" if name == "開会式" else "yard")
                workflows.set_visibility(photo, True)
        workflows.change_event_status(event, "published")
        _, both = issue_code(event, [albums[0], albums[2]], label="1年生と開会式")
        _, single = issue_code(event, [albums[1]], label="2年生")
        self.stdout.write(f"運営者: admin@example.com / demo-password-123\nコード（1年生と開会式）: {both}\nコード（2年生）: {single}")
