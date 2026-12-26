from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from photosales import workflows
from photosales.access.services import issue_code
from photosales.accounts.models import User
from photosales.catalog.models import Album, Event, Photo, PriceList, Product
from photosales.core.models import SiteSettings


@pytest.fixture(autouse=True)
def test_settings(settings, monkeypatch):
    """決済は模擬、メールはメモリ、署名URLは通信せずに作る。"""
    settings.PAYMENT_GATEWAY = "photosales.devtools.gateway.DevGateway"
    settings.MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}


@pytest.fixture
def site(db):
    row = SiteSettings.load()
    for name in SiteSettings.REQUIRED:
        setattr(row, name, f"{name}の見本")
    row.email = "contact@example.com"
    row.save()
    return row


class Shop:
    """試験の部品。写真のファイルは作らず、鍵だけを入れる。"""

    def __init__(self):
        self.prices = PriceList.objects.create(name="標準")
        self.product = Product.objects.create(price_list=self.prices, price=330)

    def event(self, name="秋の運動会", *, status="published", ends_in=timedelta(days=7)):
        end = timezone.now() + ends_in
        return Event.objects.create(
            name=name, price_list=self.prices, status=status, sales_end_at=end, purge_after=end + timedelta(days=60)
        )

    def album(self, event, name="1年生", photos=3, visibility="visible"):
        album = Album.objects.create(event=event, name=name)
        for _ in range(photos):
            self.photo(album, visibility)
        return album

    def photo(self, album, visibility="visible"):
        n = Photo.objects.filter(event=album.event).count() + 1
        return Photo.objects.create(
            album=album, event=album.event, number=n, byte_size=1000, width=3000, height=2000,
            processing_status="ready", visibility=visibility, original_filename=f"DSC_{n}.JPG",
            original_key=f"o/{n}", delivery_key=f"d/{n}", preview_key=f"p/{n}", thumb_key=f"t/{n}",
        )

    def code(self, *albums, **kwargs):
        """コード本体を返す。"""
        return issue_code(albums[0].event, albums, **kwargs)[1]

    def enter(self, client, *albums):
        """コードで入った状態にする（画面を通さず、セッションに直接入れる）。"""
        row, _ = issue_code(albums[0].event, albums)
        session = client.session
        session["codes"] = [*session.get("codes", []), row.pk]
        session.save()
        return row

    def order(self, client, album, count=2, *, email="buyer@example.com", paid=True):
        """clientのセッションで注文する。paid=Trueなら支払いと履行まで済ませる。"""
        self.enter(client, album)
        photos = list(album.photos.filter(visibility="visible")[:count])
        request = _Request(client.session)
        request.session["carts"] = {str(album.event_id): [str(p.pk) for p in photos]}
        order, _ = workflows.place_order(request, album.event, email, 330 * len(photos))
        request.session.save()
        if paid:
            sid = order.payment.checkout_session_id
            workflows.get_gateway().pay(sid)
            workflows.settle_payment(sid)
        order.refresh_from_db()
        return order


class _Request:
    def __init__(self, session):
        self.session = session


@pytest.fixture
def shop(site):
    return Shop()


@pytest.fixture
def operator(db):
    return User.objects.create_superuser("admin@example.com", "demo-password-123", display_name="運営担当")


@pytest.fixture
def run_jobs(transactional_db):
    """溜まったジョブを、その場で全部動かす。"""
    from procrastinate.contrib.django import app

    with connection.cursor() as c:  # ジョブの表はDjangoの後片付けの対象外なので、前の試験の残りを消す
        c.execute("delete from procrastinate_jobs")
        c.execute("delete from procrastinate_workers")

    def run():
        while True:
            with connection.cursor() as c:
                c.execute("update procrastinate_jobs set scheduled_at = now() where status = 'todo'")
                if not c.rowcount:
                    return
            with app.replace_connector(app.connector.get_worker_connector()) as worker_app:
                worker_app.run_worker(wait=False, install_signal_handlers=False, listen_notify=False)

    return run
