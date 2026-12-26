"""購入者の「見る・選ぶ」画面（B01〜B05）と公開ページ。"""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from photosales.access import services as access
from photosales.access.models import AccessAttempt
from photosales.catalog.models import DeletionRequest, Photo
from photosales.ordering.links import create_link, revoke_links
from photosales.ordering.models import EmailMessage
from photosales.storefront import views_browse

pytestmark = pytest.mark.django_db
HTMX = {"HX-Request": "true"}


@pytest.fixture
def event(shop):
    return shop.event()


@pytest.fixture
def album(shop, event):
    return shop.album(event)


def url(name, obj, *args):
    return reverse(name, args=[obj.pk, *args])


def enter(client, code):
    return client.post("/", {"code": code})


def cart_of(client, event):
    return client.session.get("carts", {}).get(str(event.pk), [])


# --- 権限（state-transitions.md 10 の1） ---

def assert_photo_refused(client, photo, status):
    """一覧以外の、写真1枚に関わる入口がすべて拒否される。"""
    before = cart_of(client, photo.event)
    for r in (
        client.get(url("photo_detail", photo)),
        client.get(url("deletion_request", photo)),
        client.post(url("deletion_request", photo), {"reason": "x"}),
        client.post(url("toggle_photo", photo), {"on": "1"}),
    ):
        assert r.status_code == status
    for size in ("thumb", "preview"):
        assert client.get(url("photo_media", photo, size)).status_code == 404
    assert cart_of(client, photo.event) == before
    assert not DeletionRequest.objects.exists()


def test_other_album_is_refused(shop, event, album, client):
    other = shop.album(event, "2年生")
    shop.enter(client, album)
    photo = other.photos.first()
    assert_photo_refused(client, photo, 404)
    assert client.get(url("photo_list", other)).status_code == 404
    r = client.get(url("photo_list", album), {"number": photo.number})
    assert r.status_code == 200 and "見つかりませんでした" in r.content.decode()
    assert "2年生" not in client.get(url("album_list", event)).content.decode()


def test_other_event_is_refused(shop, album, client):
    other = shop.album(shop.event("音楽会"), "合唱", photos=5)
    shop.enter(client, album)
    assert_photo_refused(client, other.photos.first(), 404)
    assert client.get(url("photo_list", other)).status_code == 404
    assert client.get(url("album_list", other.event)).status_code == 404
    assert "見つかりませんでした" in client.get(url("photo_list", album), {"number": 5}).content.decode()


@pytest.mark.parametrize("how", ["revoked", "expired", "closed", "ended", "none"])
def test_dead_code_goes_back_to_entry(shop, event, album, client, how):
    if how != "none":
        code = shop.enter(client, album)
        assert client.get(url("photo_list", album)).status_code == 200
    if how == "revoked":
        access.revoke_code(code)
    elif how == "expired":
        code.expires_at = timezone.now() - timedelta(seconds=1)
        code.save()
    elif how == "closed":
        type(event).objects.filter(pk=event.pk).update(status="closed")
    elif how == "ended":
        type(event).objects.filter(pk=event.pk).update(sales_end_at=timezone.now() - timedelta(seconds=1))
    photo = album.photos.first()
    assert_photo_refused(client, photo, 302)
    for r in (
        client.get(url("photo_list", album)), client.get(url("album_list", event)),
        client.get(url("photo_list", album), {"number": photo.number}),
    ):
        assert r.status_code == 302 and r["Location"] == "/?need=code"
    assert client.post(url("toggle_photo", photo), headers=HTMX)["HX-Redirect"] == "/?need=code"
    page = client.get("/?need=code").content.decode()
    assert ("使えなくなりました" in page) == (how != "none")
    assert "アクセスコード" in page
    assert not client.session.get("codes")


@pytest.mark.parametrize("visibility", ["hidden", "deleted"])
def test_hidden_photo_is_refused(shop, album, client, visibility):
    shop.enter(client, album)
    photo = shop.photo(album, visibility)
    assert_photo_refused(client, photo, 404)
    page = client.get(url("photo_list", album)).content.decode()
    assert str(photo.pk) not in page and "3枚" in page
    assert "見つかりませんでした" in client.get(url("photo_list", album), {"number": photo.number}).content.decode()


def test_some_codes_died(shop, event, album, client):
    """片方のコードだけが失効した時は、理由を伝えて残りの写真へ案内する。"""
    lost, never = shop.album(event, "2年生"), shop.album(event, "3年生")
    shop.enter(client, album)
    dead = shop.enter(client, lost)
    access.revoke_code(dead)
    places = [client.get(url("photo_detail", a.photos.first())) for a in (lost, never)]
    places.append(client.get("/photos/00000000-0000-0000-0000-000000000000/"))
    # 範囲外の写真があるかどうかは、応答の違いからわからない
    assert {(r.status_code, r["Location"]) for r in places} == {(302, "/?need=code")}
    assert client.post(url("toggle_photo", lost.photos.first()), headers=HTMX)["HX-Redirect"] == "/?need=code"
    assert client.get(url("photo_list", album)).status_code == 200
    page = client.get("/?need=code").content.decode()
    assert "一部のコードが使えなくなりました" in page and url("photo_list", album) in page and "2年生" not in page
    assert "一部のコード" not in client.get("/").content.decode()
    assert client.get(url("photo_detail", lost.photos.first())).status_code == 404


def test_media_redirects_to_short_lived_url(shop, album, client):
    shop.enter(client, album)
    photo = album.photos.first()
    r = client.get(url("photo_media", photo, "thumb"))
    assert r.status_code == 302 and "/t/1?" in r["Location"] and "X-Amz-Expires=300" in r["Location"]
    assert "no-store" in r["Cache-Control"]
    for size in ("delivery", "original", "upload_key"):
        assert client.get(url("photo_media", photo, size)).status_code == 404


# --- B01 ---

def test_code_opens_the_only_album(shop, album, client):
    code = shop.code(album)
    r = enter(client, f"{code[:5].lower()}-{code[5:]} ")
    assert r["Location"] == url("photo_list", album)
    assert "no-store" in client.get(r["Location"])["Cache-Control"]
    page = client.get("/").content.decode()
    assert "秋の運動会の続きを見る" in page and code not in page


def test_code_with_albums_opens_album_list_and_merges(shop, event, album, client):
    second = shop.album(event, "2年生", photos=2)
    enter(client, shop.code(album))
    r = enter(client, shop.code(second))
    assert r["Location"] == url("album_list", event)
    page = client.get(r["Location"]).content.decode()
    assert "1年生" in page and "2年生" in page and "3枚" in page and "2枚" in page


def test_code_of_other_event_moves_there(shop, album, client):
    other = shop.album(shop.event("音楽会"), "合唱")
    enter(client, shop.code(album))
    assert enter(client, shop.code(other))["Location"] == url("photo_list", other)


def test_session_key_changes_on_success(shop, album, client):
    session = client.session
    session["x"] = 1
    session.save()
    old = session.session_key
    enter(client, shop.code(album))
    assert client.session.session_key != old and client.session["x"] == 1


def test_wrong_revoked_expired_look_the_same(shop, album, client):
    revoked, plain = access.issue_code(album.event, [album])
    access.revoke_code(revoked)
    expired = shop.code(album, expires_at=timezone.now() - timedelta(days=1))
    bodies = set()
    for value in ("AAAAA22222", plain, expired):
        r = enter(client, value)
        page = r.content.decode()
        assert r.status_code == 200 and f'value="{value}"' in page
        token = page.split('name="csrfmiddlewaretoken" value="')[1].split('"')[0]
        bodies.add(page.replace(value, "").replace(token, ""))
    assert len(bodies) == 1 and "開けませんでした" in bodies.pop()
    assert AccessAttempt.objects.filter(succeeded=False).count() == 3


def test_too_many_attempts_wait(shop, album, client):
    for _ in range(5):
        enter(client, "AAAAA22222")
    r = enter(client, shop.code(album))
    assert r.status_code == 429 and int(r["Retry-After"]) >= 1
    assert "data-wait" in r.content.decode() and not client.session.get("codes")
    assert AccessAttempt.objects.count() == 5


def test_device_cookie(client, site, settings):
    settings.SESSION_COOKIE_SECURE = True
    cookie = client.get("/").cookies["device"]
    assert cookie["httponly"] and cookie["samesite"] == "Lax" and cookie["secure"]
    assert "device" not in client.get("/").cookies


def test_empty_code_is_not_an_attempt(client, site):
    assert "入力してください" in enter(client, " - ").content.decode()
    assert not AccessAttempt.objects.exists()


def test_closed_event(shop, client):
    album = shop.album(shop.event(ends_in=timedelta(days=-1)))
    page = enter(client, shop.code(album)).content.decode()
    assert "販売は終了しました" in page and "写真を消してほしい方" in page and "contact@example.com" in page
    assert not client.session.get("codes")


# --- B03・B04 ---

@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(views_browse, "PAGE_SIZE", 2)


def test_pages_and_number_search(shop, event, client, small_pages):
    first, second = shop.album(event, photos=5), shop.album(event, "2年生", photos=3)
    shop.enter(client, first, second)
    page = client.get(url("photo_list", first), {"page": 2}).content.decode()
    assert "5枚中 3〜4枚" in page and "次の1枚" in page and page.count("1枚330円") == 1
    assert client.get(url("photo_list", first), {"number": "No.０００４"})["Location"] == (
        url("photo_list", first) + "?page=2#photo-0004")
    assert client.get(url("photo_list", first), {"number": "8"})["Location"] == (
        url("photo_list", second) + "?page=2#photo-0008")
    for bad in ("abc", "9" * 20, "999"):
        assert "見つかりませんでした" in client.get(url("photo_list", first), {"number": bad}).content.decode()


def test_detail_position_and_neighbours(shop, album, client, small_pages):
    shop.enter(client, album)
    one, two, three = album.photos.order_by("number")
    Photo.objects.filter(pk=one.pk).update(visibility="hidden")
    page = client.get(url("photo_detail", two)).content.decode()
    assert "1 / 2枚" in page and "最初の写真" in page and url("photo_detail", three) in page
    assert str(one.pk) not in page
    assert url("photo_list", album) + "#photo-0002" in page


def test_select_without_js(shop, event, album, client, small_pages):
    shop.enter(client, album)
    photo = album.photos.last()
    r = client.post(url("toggle_photo", photo), {"on": "1", "next": "https://evil.example/"})
    assert r["Location"] == url("photo_list", album) + "?page=2#photo-0003"
    client.post(url("toggle_photo", photo), {"on": "1"})
    assert cart_of(client, event) == [str(photo.pk)]
    r = client.post(url("toggle_photo", photo), {"on": "0", "view": "detail"})
    assert r["Location"] == url("photo_detail", photo) and cart_of(client, event) == []
    assert client.get(url("toggle_photo", photo)).status_code == 405


def test_select_with_htmx_updates_dock(shop, album, client):
    shop.enter(client, album)
    a, b, _ = album.photos.order_by("number")
    client.post(url("toggle_photo", a), {"on": "1"}, headers=HTMX)
    page = client.post(url("toggle_photo", b), {"on": "1"}, headers=HTMX).content.decode()
    assert "選択中" in page and "<strong>2枚</strong><span>660円" in page and "<html" not in page
    page = client.post(url("toggle_photo", b), {"on": "0", "view": "detail"}, headers=HTMX).content.decode()
    assert "この写真を選ぶ" in page and "<strong>1枚</strong><span>330円" in page and "cart-link" not in page


def test_select_needs_csrf_token(shop, album):
    client = Client(enforce_csrf_checks=True)
    shop.enter(client, album)
    assert client.post(url("toggle_photo", album.photos.first())).status_code == 403


def test_purchased_mark(shop, album, client):
    shop.order(client, album, count=1)
    assert client.get(url("photo_list", album)).content.decode().count("購入済み") == 1


def test_own_orders_are_linked(shop, event, album, client):
    order = shop.order(client, album, count=1)
    link = reverse("order_detail", args=[order.number])
    bought, other = album.photos.order_by("number")[:2]
    assert link in client.get("/").content.decode()
    assert link in client.get(url("photo_detail", bought)).content.decode()
    assert link not in client.get(url("photo_detail", other)).content.decode()
    assert link not in Client().get("/").content.decode()
    type(event).objects.filter(pk=event.pk).update(status="closed")
    assert link in enter(client, shop.code(album)).content.decode()  # 販売終了の画面


def test_revoked_link_is_not_offered(shop, album, client):
    order = shop.order(Client(), album, count=1)
    link = reverse("order_detail", args=[order.number])
    client.get(reverse("open_order_link", args=[create_link(order)]))
    shop.enter(client, album)
    photo = url("photo_detail", order.items.first().photo)
    assert link in client.get("/").content.decode() and link in client.get(photo).content.decode()
    revoke_links(order)
    assert link not in client.get("/").content.decode()
    page = client.get(photo).content.decode()
    assert link not in page and "購入時のメールにあるリンク" in page


def test_unpaid_order_is_not_offered(shop, album, client):
    order = shop.order(client, album, paid=False)
    assert order.number not in client.get("/").content.decode()


def test_select_error_is_in_the_dock(shop, album, client):
    shop.enter(client, album)
    for page in (url("photo_list", album), url("photo_detail", album.photos.first())):
        text = client.get(page).content.decode()
        assert text.count('id="select-error"') == 1
        assert text.index('class="dock"') < text.index('id="select-error"')


def test_nul_characters_do_not_break(shop, album, client):
    """DBが受け付けない文字を、どの入力から送っても500にしない。"""
    assert enter(client, "\0" * 10).status_code == 200
    assert enter(client, "AAAAA\0" + "2222").status_code == 200
    shop.enter(client, album)
    for query in ({"number": "\0"}, {"number": "1\0"}, {"page": "\0"}):
        assert client.get(url("photo_list", album), query).status_code in (200, 302)
    photo = album.photos.first()
    assert client.post(url("toggle_photo", photo), {"on": "\0", "view": "\0"}).status_code == 302
    for data in ({"reason": "a\0"}, {"contact": "a\0"}):
        r = client.post(url("deletion_request", photo), data)
        assert r.status_code == 200 and "-error" in r.content.decode()
    assert not DeletionRequest.objects.exists()


# --- B05 ---

def test_deletion_request_once(shop, album, client):
    shop.enter(client, album)
    photo = album.photos.first()
    for _ in range(3):
        r = client.post(url("deletion_request", photo), {"reason": "本人の希望", "contact": "a@example.com"})
        assert r.status_code == 302
    row = DeletionRequest.objects.get()
    assert (row.photo, row.reason, row.contact, row.status) == (photo, "本人の希望", "a@example.com", "received")
    page = client.get(url("deletion_request", photo)).content.decode()
    assert "受け付けました" in page and "運営者からお送りします" in page


def test_deletion_request_without_contact(shop, album, client):
    shop.enter(client, album)
    photo = album.photos.first()
    client.post(url("deletion_request", photo), {})
    assert DeletionRequest.objects.get().contact is None
    assert "返事は届きません" in client.get(url("deletion_request", photo)).content.decode()


def fresh_client(row):
    """Cookieを捨てて、同じコードで入り直した端末。"""
    client = Client()
    session = client.session
    session["codes"] = [row.pk]
    session.save()
    return client


def ask(row, photo, reason):
    return fresh_client(row).post(url("deletion_request", photo), {"reason": reason})


def test_deletion_requests_are_limited_per_code_and_photo(shop, album):
    row = shop.enter(Client(), album)
    photo, other = album.photos.all()[:2]
    assert [ask(row, photo, f"理由{n}").status_code for n in range(3)] == [302] * 3
    r = ask(row, photo, "理由3")
    page = r.content.decode()
    assert r.status_code == 429 and DeletionRequest.objects.count() == 3
    assert "すでに受け付けています" in page and "今回書いた内容は送られていません" in page and "contact@example.com" in page
    # 二重に押した2回目、ほかの写真、ほかのコードは止めない
    assert ask(row, photo, "理由2").status_code == 302 and DeletionRequest.objects.count() == 3
    assert ask(row, other, "理由").status_code == 302
    assert ask(shop.enter(Client(), album), photo, "別の家庭").status_code == 302
    # 対応が済むか1日たてば、また送れる
    DeletionRequest.objects.filter(photo=photo, reason="理由0").update(status="rejected")
    assert ask(row, photo, "理由4").status_code == 302
    assert ask(row, photo, "理由5").status_code == 429
    DeletionRequest.objects.update(created_at=timezone.now() - timedelta(hours=25))
    assert ask(row, photo, "理由5").status_code == 302


def test_deletion_request_tells_operator(shop, album, client):
    shop.enter(client, album)
    client.post(url("deletion_request", album.photos.first()), {"reason": "本人の希望"})
    assert EmailMessage.objects.filter(kind="operator_alert", to_email="contact@example.com").count() == 1


def test_deletion_request_too_long(shop, album, client):
    shop.enter(client, album)
    r = client.post(url("deletion_request", album.photos.first()), {"reason": "あ" * 1001})
    assert r.status_code == 200 and "reason-error" in r.content.decode()
    assert not DeletionRequest.objects.exists()


# --- 公開ページ ---

def test_public_pages(client, site):
    site.invoice_number = "T1234567890123"
    site.privacy_text = "<b>文面</b>"
    site.save()
    assert 'id="contact"' in client.get("/about/").content.decode()
    page = client.get("/legal/tokushoho/").content.decode()
    for text in ("seller_nameの見本", "representativeの見本", "addressの見本", "phoneの見本", "T1234567890123"):
        assert text in page
    page = client.get("/legal/privacy/").content.decode()
    assert "削除・非公開を依頼する" in page and "mailto:contact@example.com" in page and "&lt;b&gt;" in page
    assert client.get("/legal/terms/").status_code == 200


def test_not_found_page(client, site):
    r = client.get("/nai/")
    assert r.status_code == 404 and "ページが見つかりません" in r.content.decode()
