"""買う・受け取る画面（B06〜B10）、注文リンク、ダウンロード、メール。"""

import re
import threading
from datetime import timedelta

import pytest
import stripe
from django.core import mail
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from photosales import workflows as w
from photosales.access.services import revoke_code
from photosales.core.models import AuditLog
from photosales.delivery.models import DownloadGrant
from photosales.ordering.links import create_link, revoke_links
from photosales.ordering.models import Order
from photosales.storefront.views_purchase import clean_email, suggest_email

pytestmark = pytest.mark.django_db
gw = w.get_gateway


@pytest.fixture
def album(shop):
    return shop.album(shop.event())


@pytest.fixture
def buyer(shop, album, client):
    """写真を2枚選んだ購入者。"""
    client.access_code = shop.enter(client, album)
    choose(client, album, 2)
    return client


def choose(client, album, count):
    session = client.session
    session["carts"] = {str(album.event_id): [str(p.pk) for p in album.photos.all()[:count]]}
    session.save()


def in_cart(client, album):
    return client.session["carts"][str(album.event_id)]


def body(response):
    return response.content.decode()


def cart_url(album):
    return reverse("cart", args=[album.event_id])


def confirm_url(album):
    return reverse("confirm", args=[album.event_id])


def form_of(client, album, **over):
    """最終確認の画面を開いて、送る値を作る。"""
    page = body(client.get(confirm_url(album)))
    data = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page))
    return data | {"email": "buyer@example.com", "email2": "buyer@example.com"} | over


def return_url(order):
    return reverse("checkout_return") + f"?order={order.number}"


def order_url(order, name="order_detail", *args):
    return reverse(name, args=[order.number, *args])


def refresh(order):
    return Order.objects.get(pk=order.pk)


# --- B06 ---

def test_cart_reports_removed_photos_and_recalculates(buyer, album):
    gone = album.photos.first()
    w.set_visibility(gone, False)
    page = body(buyer.get(cart_url(album)))
    assert f"写真{gone.tag}は購入できなくなりました" in page and "1枚の合計" in page and "330円" in page
    assert "購入できなくなりました" not in body(buyer.get(cart_url(album)))


def test_cart_remove_and_empty(buyer, album):
    for photo in album.photos.all()[:2]:
        url = reverse("cart_remove", args=[album.event_id, photo.pk])
        assert buyer.get(url).status_code == 405
        page = body(buyer.post(url, follow=True))
        assert f"写真{photo.tag}をカートから外しました" in page
    assert "カートに写真は入っていません" in page
    assert buyer.get(confirm_url(album)).url == cart_url(album)


@pytest.mark.parametrize("why", ["closed", "revoked", "no_code"])
def test_cart_and_confirm_return_to_code_entry(buyer, album, why):
    if why == "closed":
        w.change_event_status(album.event, "closed")
    elif why == "revoked":
        revoke_code(buyer.access_code)
    who = Client() if why == "no_code" else buyer
    for url in (cart_url(album), confirm_url(album)):
        assert who.get(url).url == reverse("code_entry")
        assert "no-store" in who.get(url)["Cache-Control"]
    assert who.post(confirm_url(album)).url == reverse("code_entry")
    assert not Order.objects.exists()


# --- B07 ---

def test_confirm_shows_every_required_item(buyer, album, site):
    page = body(buyer.get(confirm_url(album)))
    assert page.count("<strong>660円</strong>") == 2
    for text in ("ダウンロード版", "330円 × 2枚", "クレジットカード", "支払時期", "すぐにダウンロードできます", "申込期間",
                 site.refund_policy_text, "30日間", "100回まで", "支払いが終わるまで請求はありません",
                 reverse("terms"), reverse("privacy")):
        assert text in page, text


def test_order_goes_to_payment(buyer, album):
    response = buyer.post(confirm_url(album), form_of(buyer, album, email=" Ｂuyer＠Example.com ", email2="buyer@example.com"))
    order = Order.objects.get()
    assert response.url.startswith("/dev/checkout/")
    assert (order.buyer_email, order.total, order.items.count()) == ("Buyer@example.com", 660, 2)


@pytest.mark.parametrize("over, message", [
    ({"email": ""}, "メールアドレスを入力してください"),
    ({"email": "buyer"}, "の形で入力してください"),
    ({"email2": ""}, "もう一度入力してください"),
    ({"email2": "other@example.com"}, "2つのメールアドレスが違います"),
])
def test_bad_email_keeps_input(buyer, album, over, message):
    data = form_of(buyer, album, **over)
    page = body(buyer.post(confirm_url(album), data, follow=True))
    assert message in page and f'value="{data["email"]}"' in page and f'value="{data["email2"]}"' in page
    assert not Order.objects.exists()


@pytest.mark.parametrize("choice, sent_to", [("fix", "a@gmail.com"), ("keep", "a@gmial.com")])
def test_typo_is_confirmed_not_blocked(buyer, album, choice, sent_to):
    typo = {"email": "a@gmial.com", "email2": "a@gmial.com"}
    page = body(buyer.post(confirm_url(album), form_of(buyer, album, **typo), follow=True))
    assert "a@gmail.com" in page and "のままにする" in page and not Order.objects.exists()
    buyer.post(confirm_url(album), form_of(buyer, album, **typo, email_choice=choice))
    assert Order.objects.get().buyer_email == sent_to


def test_email_helpers():
    assert clean_email("　ｔａｒｏ＠ｄｏｃｏｍｏ。ｎｅ．ｊｐ ") == "taro@docomo.ne.jp"
    assert suggest_email("x@outlook.con") == "x@outlook.com"
    assert suggest_email("x@gmail.com") is None and suggest_email("x@school.ed.jp") is None


@pytest.mark.parametrize("total", ["1", "", "-660", "abc", "９９９"])
def test_tampered_total_makes_no_order(buyer, album, total):
    page = body(buyer.post(confirm_url(album), form_of(buyer, album, shown_total=total), follow=True))
    assert "まだ" in page and not Order.objects.exists()


def test_changes_are_explained(buyer, album, shop):
    data = form_of(buyer, album)
    shop.product.price = 440
    shop.product.save()
    gone = album.photos.first()
    w.set_visibility(gone, False)
    page = body(buyer.post(confirm_url(album), data, follow=True))
    for text in (f"写真{gone.tag}は購入できなくなった", "枚数が2枚から1枚", "単価が330円から440円", "合計が660円から440円"):
        assert text in page, text
    assert not Order.objects.exists()
    assert buyer.post(confirm_url(album), form_of(buyer, album)).url.startswith("/dev/checkout/")
    assert Order.objects.get().total == 440


def test_same_form_twice_makes_one_order(buyer, album):
    data = form_of(buyer, album)
    first, second = buyer.post(confirm_url(album), data), buyer.post(confirm_url(album), data)
    assert first.url == second.url and Order.objects.count() == 1
    # 「戻る」でメールを直した時は、直した宛先の注文になる
    changed = data | {"email": "new@example.com", "email2": "new@example.com"}
    page = body(buyer.post(confirm_url(album), changed, follow=True))
    assert "まだ支払い画面へ進んでいません" in page and Order.objects.count() == 1


def test_unknown_form_token_makes_no_order(buyer, album):
    buyer.post(confirm_url(album), form_of(buyer, album, form_token="x"))
    assert not Order.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_simultaneous_submits_make_one_order(buyer, album):
    data, key = form_of(buyer, album), buyer.session.session_key
    results = []

    def submit():
        client = Client()
        client.cookies["sessionid"] = key
        results.append(client.post(confirm_url(album), data))
        connection.close()

    threads = [threading.Thread(target=submit) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert {r.status_code for r in results} == {302} and len({r.url for r in results}) == 1
    order = Order.objects.get()
    assert buyer.get(return_url(order)).status_code == 200  # 注文を見る権限が消えていない


def test_payment_page_failure_says_no_charge(buyer, album, monkeypatch):
    def fail(*args, **kwargs):
        raise stripe.APIConnectionError("x")

    data = form_of(buyer, album)
    monkeypatch.setattr("photosales.devtools.gateway.DevGateway.create_session", fail)
    response = buyer.post(confirm_url(album), data)
    assert response.url == confirm_url(album)  # 画面はGETで出す（「戻る」で壊れないように）
    assert "請求もありません" in body(buyer.get(confirm_url(album)))
    assert "請求もありません" not in body(buyer.get(confirm_url(album)))
    assert Order.objects.get().payment_status == "canceled"
    monkeypatch.undo()
    assert len(in_cart(buyer, album)) == 2


def test_already_paid_shows_previous_order(buyer, album):
    buyer.post(confirm_url(album), form_of(buyer, album))
    order = Order.objects.get()
    choose(buyer, album, 3)
    data = form_of(buyer, album)
    gw().pay(order.payment.checkout_session_id)
    response = buyer.post(confirm_url(album), data, follow=True)
    page = body(response)
    assert order.number in page and "前の注文の支払いが済んでいた" in page
    assert "残っている1枚は、まだ注文していません" in page and cart_url(album) in page
    assert Order.objects.count() == 1


def test_paid_photos_are_not_ordered_twice_by_accident(buyer, album):
    """支払い後、戻り先を開かずにカートへ戻った時。"""
    buyer.post(confirm_url(album), form_of(buyer, album))
    order, data = Order.objects.get(), form_of(buyer, album)
    gw().pay(order.payment.checkout_session_id)
    w.settle_payment(order.payment.checkout_session_id)
    assert "previous=1" in buyer.post(confirm_url(album), data).url
    assert Order.objects.count() == 1 and in_cart(buyer, album) == []
    # 自分で選び直した時は買える
    choose(buyer, album, 1)
    assert "購入済みの写真です" in body(buyer.get(cart_url(album)))
    assert buyer.post(confirm_url(album), form_of(buyer, album)).url.startswith("/dev/checkout/")


def test_back_to_cart_after_payment_shows_order(client, album, shop):
    """支払いの後に「戻る」か別タブで来た時。写真はもうカートから外れている。"""
    order = shop.order(client, album)
    client.get(return_url(order))
    assert in_cart(client, album) == []
    for url in (cart_url(album), confirm_url(album)):
        page = body(client.get(url, follow=True))
        assert "お支払いは済んでいます" in page and order_url(order) in page
    choose(client, album, 3)
    assert "お支払いは済んでいます" not in body(client.get(cart_url(album)))


def test_empty_cart_does_not_claim_payment(client, album, shop):
    shop.order(client, album, paid=False)
    choose(client, album, 0)
    shop.order(client, shop.album(shop.event("音楽会")))  # ほかのイベントの注文
    link_order = shop.order(Client(), album)
    client.get(reverse("open_order_link", args=[create_link(link_order)]))
    assert "お支払いは済んでいます" in body(client.get(cart_url(album)))
    revoke_links(link_order)
    assert "お支払いは済んでいます" not in body(client.get(cart_url(album)))


# --- B08 ---

def test_return_waits_then_moves_to_order(buyer, album):
    buyer.post(confirm_url(album), form_of(buyer, album))
    order = Order.objects.get()
    page = body(buyer.get(return_url(order)))
    assert "もう一度支払う必要はありません" in page and 'hx-trigger="every 4s"' in page and "<noscript><meta" in page
    assert buyer.get(return_url(order) + "&poll=1").status_code == 204
    choose(buyer, album, 3)
    gw().pay(order.payment.checkout_session_id)
    type(order.payment).objects.update(last_synced_at=None)
    assert buyer.get(return_url(order) + "&poll=1")["HX-Redirect"] == return_url(order)
    assert buyer.get(return_url(order)).url == order_url(order)
    assert in_cart(buyer, album) == [str(album.photos.last().pk)]


def test_long_wait_shows_contact(buyer, album, shop):
    order = shop.order(buyer, album, paid=False)
    buyer.get(return_url(order))
    session = buyer.session
    session["checking_since"] = {str(order.pk): session["checking_since"][str(order.pk)] - 601}
    session.save()
    assert "確認に時間がかかっています" in body(buyer.get(return_url(order)))
    late = body(buyer.get(return_url(order) + "&poll=1"))
    assert order.number in late and "contact@example.com" in late and "every 30s" in late
    assert buyer.get(return_url(order) + "&poll=late").status_code == 204


def test_waiting_page_says_each_thing_once(buyer, album, shop):
    order = shop.order(buyer, album, paid=False)
    page = body(buyer.get(return_url(order)))
    assert page.count("もう一度支払") == 1 and page.count("10分たっても") == 1
    session = buyer.session
    session["checking_since"] = {str(order.pk): session["checking_since"][str(order.pk)] - 601}
    session.save()
    page = body(buyer.get(return_url(order)))
    assert page.count("もう一度支払") == 1 and "10分たっても" not in page and page.count("mailto:") == 1


def test_network_failure_is_shown_as_checking(client, album, shop, monkeypatch):
    order = shop.order(client, album, paid=False)

    def fail(*args):
        raise stripe.APIConnectionError("x")

    monkeypatch.setattr("photosales.devtools.gateway.DevGateway.retrieve_session", fail)
    response = client.get(return_url(order))
    assert response.status_code == 200 and "支払いを確認しています" in body(response)


def test_expired_payment_page(client, album, shop):
    order = shop.order(client, album, paid=False)
    gw().expire_session(order.payment.checkout_session_id)
    page = body(client.get(return_url(order)))
    assert "支払いは完了していません" in page and "請求はありません" in page and cart_url(album) in page
    assert client.get(order_url(order)).url == return_url(order)


def test_paid_but_not_delivered(client, album, shop):
    order = shop.order(client, album, paid=False)
    gw().pay(order.payment.checkout_session_id, amount_total=1)
    page = body(client.get(return_url(order)))
    assert "支払いは受け取り済み" in page and "もう一度支払う必要はありません" in page
    assert order.number in page and "contact@example.com" in page
    assert client.get(order_url(order)).url == return_url(order)
    item = order.items.first()
    assert client.post(order_url(order, "download", item.pk)).status_code == 409


# --- 注文リンクと権限 ---

def test_link_opens_order_and_hides_token(client, album, shop):
    order = shop.order(Client(), album)
    token = create_link(order)
    before = client.session.session_key
    response = client.get(reverse("open_order_link", args=[token]))
    assert response.url == order_url(order) and token not in response.url
    assert client.session.session_key != before
    assert client.get(order_url(order)).status_code == 200


def test_revoked_or_wrong_link(client, album, shop):
    order = shop.order(Client(), album)
    token = create_link(order)
    client.get(reverse("open_order_link", args=[token]))
    revoke_links(order)
    assert client.get(order_url(order)).status_code == 404  # 開いた後に失効しても効く
    for t in (token, "wrong"):
        response = client.get(reverse("open_order_link", args=[t]))
        assert response.status_code == 404 and "送り直した" in body(response) and "保存期限" in body(response)
        assert "contact@example.com" in body(response) and t not in body(response).replace("wrong", "")


def test_other_peoples_order_is_404(client, album, shop, settings):
    order, item = shop.order(Client(), album), None
    item = order.items.first()
    shop.order(client, album)  # 自分の注文があっても、他人の注文は見られない
    missing = client.get(reverse("order_detail", args=["20260101-XXXXXX"]))
    for url in (order_url(order), order_url(order, "receipt"), return_url(order), return_url(order) + "&poll=1"):
        response = client.get(url)
        assert response.status_code == 404 and order.number not in body(response)
        assert "buyer@" not in body(response)
    assert missing.status_code == 404
    assert client.get(order_url(order, "order_thumb", item.pk)).status_code == 404
    assert client.post(order_url(order, "download", item.pk)).status_code == 404
    assert DownloadGrant.objects.get(order_item=item).used_count == 0


def test_item_of_another_order_is_404(client, album, shop):
    mine, item = shop.order(client, album), shop.order(Client(), album).items.first()
    assert client.post(order_url(mine, "download", item.pk)).status_code == 404
    assert client.get(order_url(mine, "order_thumb", item.pk)).status_code == 404


@pytest.mark.parametrize("number", ["%00", "20260101-AAAA%00A", "x", "20260101-aaaaaa", "%F0%9F%93%B7"])
def test_malformed_order_number_is_404(client, site, number):
    for path in (f"/orders/{number}/", f"/orders/{number}/receipt/", f"/orders/{number}/items/1/thumb",
                 f"/checkout/return/?order={number}", f"/checkout/return/?poll=1&order={number}"):
        assert client.get(path).status_code == 404, path
    assert client.post(f"/orders/{number}/items/1/download").status_code == 404
    assert client.get("/o/%00").status_code == 404


def test_nul_in_confirm_form(buyer, album):
    for over in ({"form_token": "\0"}, {"email": "a\0@example.com", "email2": "a\0@example.com"},
                 {"shown_total": "\0"}, {"email_choice": "\0"}):
        if "email_choice" in over:
            over |= {"email": "a@gmial.com", "email2": "a@gmial.com"}
        assert buyer.post(confirm_url(album), form_of(buyer, album, **over)).url == confirm_url(album)
        assert buyer.get(confirm_url(album)).status_code == 200
    assert not Order.objects.exists()


# --- B09とダウンロード ---

def test_order_page(client, album, shop):
    order = shop.order(client, album)
    page = body(client.get(order_url(order)))
    assert "写真を保存できます" in page and page.count("100回まで") == 1 and "あと" not in page
    assert "bu•••@example.com" in page and "buyer@example.com" not in page
    assert order_url(order, "receipt") in page and "iPhone" in page
    for word in ("履行", "Checkout", "grant", "Grant"):
        assert word not in page


def test_order_page_has_room_for_save_notice(client, album, shop):
    page = body(client.get(order_url(shop.order(client, album))))
    assert page.count("data-saved hidden>保存を<wbr>始めました") == 2


def test_previous_order_offers_cart_only_when_it_has_photos(client, album, shop):
    order = shop.order(client, album)
    choose(client, album, 0)
    page = body(client.get(order_url(order) + "?previous=1"))
    assert "前の注文の支払いが済んでいた" in page and "カートへ戻る" not in page
    choose(client, album, 1)
    assert "カートへ戻る" in body(client.get(order_url(order) + "?previous=1"))


def test_download(client, album, shop):
    order = shop.order(client, album)
    item = order.items.first()
    url = order_url(order, "download", item.pk)
    assert client.get(url).status_code == 405
    response = client.post(url)
    assert response.status_code == 303 and f"/{item.photo.delivery_key}?" in response.url
    assert "attachment" in response.url and "0001.jpg" in response.url and "no-store" in response["Cache-Control"]
    assert DownloadGrant.objects.get(order_item=item).used_count == 1
    log = AuditLog.objects.get(action="download")
    assert (log.actor_type, log.target_id) == ("buyer", str(item.pk)) and "http" not in str(log.detail)


def test_csrf_is_required(album, shop):
    client = Client(enforce_csrf_checks=True)
    order = shop.order(client, album)
    assert client.post(order_url(order, "download", order.items.first().pk)).status_code == 403


def test_last_download_then_used_up(client, album, shop):
    order = shop.order(client, album)
    item = order.items.first()
    DownloadGrant.objects.filter(order_item=item).update(used_count=99)
    assert "あと1回保存できます" in body(client.get(order_url(order)))
    url = order_url(order, "download", item.pk)
    assert client.post(url).status_code == 303
    response = client.post(url)
    assert response.status_code == 403 and "使い切りました" in body(response)
    assert "contact@example.com" in body(response) and AuditLog.objects.filter(action="download").count() == 1
    page = body(client.get(order_url(order)))
    assert "写真を保存できます" in page and "使い切りました" in page  # もう1枚は保存できる


def test_expired_download(client, album, shop):
    order = shop.order(client, album)
    DownloadGrant.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = client.post(order_url(order, "download", order.items.first().pk))
    assert response.status_code == 410 and "期限" in body(response)
    page = body(client.get(order_url(order)))
    assert "保存の期限が過ぎました" in page and "btn-save" not in page and "contact@example.com" in page


def test_suspended_and_refunded(client, album, shop):
    order = shop.order(client, album)
    download = order_url(order, "download", order.items.first().pk)
    w.set_manual_hold(order, True)
    assert "現在ダウンロードできません" in body(client.get(order_url(order)))
    response = client.post(download)
    assert response.status_code == 403 and "現在ダウンロードできません" in body(response)
    w.set_manual_hold(order, False)
    sid = order.payment.checkout_session_id
    gw().refund(sid, 660)
    w.sync_reversals(order.payment.pk)
    page = body(client.get(order_url(order)))
    assert "返金が済みました" in page and "660円を返金しました" in page and "btn-save" not in page
    assert "返金が済んだため" in body(client.post(download))
    assert "660円は返金済み" in body(client.get(order_url(order, "receipt")))


def test_refund_pending(client, album, shop):
    order = shop.order(client, album)
    gw().refund(order.payment.checkout_session_id, 660, "pending")
    w.sync_reversals(order.payment.pk)
    assert "返金の手続き中です" in body(client.get(order_url(order)))


def test_deleted_photo(client, album, shop):
    order = shop.order(client, album)
    first, second = order.items.all()
    w.delete_photo(first.photo)
    page = body(client.get(order_url(order)))
    assert "この写真は削除されたため" in page and page.count("btn-save") == 1
    assert client.get(order_url(order, "order_thumb", first.pk)).status_code == 404
    assert client.post(order_url(order, "download", first.pk)).status_code == 410
    w.delete_photo(second.photo)
    assert "写真は削除されました" in body(client.get(order_url(order)))


def test_delivery_continues_after_sales_end(client, album, shop):
    order = shop.order(client, album)
    w.change_event_status(album.event, "closed")
    w.set_visibility(order.items.first().photo, False)
    item = order.items.first()
    thumb = client.get(order_url(order, "order_thumb", item.pk))
    assert thumb.status_code == 302 and f"/{item.photo.thumb_key}?" in thumb.url
    assert "no-store" in thumb["Cache-Control"]
    assert client.post(order_url(order, "download", item.pk)).status_code == 303


def test_unpaid_order_does_not_reveal_hidden_photo(client, album, shop):
    order = shop.order(client, album, paid=False)
    item = order.items.first()
    assert client.get(order_url(order, "order_thumb", item.pk)).status_code == 302
    w.set_visibility(item.photo, False)
    assert client.get(order_url(order, "order_thumb", item.pk)).status_code == 404


# --- B10 ---

def test_receipt(client, album, shop, site):
    site.invoice_number = "T1234567890123"
    site.save()
    order = shop.order(client, album)
    site.invoice_number, site.seller_name = "T9999999999999", "別の店"
    site.save()
    page = body(client.get(order_url(order, "receipt")))
    for text in ("660円", "10%対象", "60円", "T1234567890123", order.seller_name, order.number, "0001、0002",
                 f"{timezone.localtime(order.paid_at):%Y}年"):
        assert text in page, text
    assert "T9999999999999" not in page and "返金" not in page
    assert '<input id="receipt-name" type="text"' in page and "<form" not in page


def test_receipt_without_invoice_number_or_payment(client, album, shop):
    assert "登録番号" not in body(client.get(order_url(shop.order(client, album), "receipt")))
    unpaid = shop.order(client, album, paid=False)
    assert client.get(order_url(unpaid, "receipt")).status_code == 302


# --- メール ---

@pytest.mark.django_db(transaction=True)
def test_mails(client, album, shop, run_jobs):
    order = shop.order(client, album)
    run_jobs()
    paid = mail.outbox[-1]
    assert order.number in paid.subject and "\n" not in paid.subject
    old = re.search(r"/o/\S+", paid.body)[0]
    for text in ("保存の期限", "100回まで", "0001、0002", "660円", "contact@example.com"):
        assert text in paid.body, text
    assert Client().get(old).status_code == 302

    w.resend_link(order, new_email="new@example.com")
    run_jobs()
    resent = mail.outbox[-1]
    assert resent.to == ["new@example.com"] and "使えなくなりました" in resent.body
    assert Client().get(old).status_code == 404
    assert Client().get(re.search(r"/o/\S+", resent.body)[0]).status_code == 302

    gw().refund(order.payment.checkout_session_id, 660)
    w.sync_reversals(order.payment.pk)
    run_jobs()
    refunded = mail.outbox[-1]
    assert "返金額: 660円" in refunded.body and "/o/" not in refunded.body


@pytest.mark.django_db(transaction=True)
def test_operator_alert_has_no_personal_data(client, album, shop, run_jobs):
    order = shop.order(client, album)
    w.delete_photo(order.items.first().photo)
    from procrastinate.contrib.django.models import ProcrastinateJob
    assert ProcrastinateJob.objects.exists()
    with connection.cursor() as c:  # 写真のファイルはないので、消すジョブは動かさない
        c.execute("delete from procrastinate_jobs where task_name not like '%send_email%'")
    run_jobs()
    alert = next(m for m in mail.outbox if m.to == ["contact@example.com"])
    text = alert.subject + alert.body
    assert "1件" in alert.subject and "/admin/" in text
    assert order.number not in text and "buyer" not in text
