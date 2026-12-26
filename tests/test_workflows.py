"""業務処理。state-transitions.md 10「必ず書くテスト」のうち、画面を通さないもの。"""

import pytest
from django.core import mail

from photosales import workflows as w
from photosales.core.transitions import InvalidTransition, move
from photosales.delivery.services import claim_download
from photosales.ordering.models import Order

pytestmark = pytest.mark.django_db


@pytest.fixture
def album(shop):
    return shop.album(shop.event())


def test_paid_order_is_fulfilled_once(shop, album, client):
    order = shop.order(client, album)
    for _ in range(3):
        w.settle_payment(order.payment.checkout_session_id)
    assert (order.payment_status, order.fulfillment_status) == ("paid", "fulfilled")
    assert order.total == 660 and order.tax_amount == 60
    assert [i.grant.max_count for i in order.items.all()] == [100, 100]
    assert order.emails.filter(kind="order_paid").count() == 1


@pytest.mark.parametrize("over", [{"amount_total": 1}, {"currency": "USD"}, {"livemode": True}])
def test_mismatch_is_not_fulfilled(shop, album, client, over):
    order = shop.order(client, album, paid=False)
    w.get_gateway().pay(order.payment.checkout_session_id, **over)
    w.settle_payment(order.payment.checkout_session_id)
    order.refresh_from_db()
    assert (order.payment_status, order.fulfillment_status) == ("paid", "unfulfilled")
    assert order.attention_reason == "payment_mismatch"


def test_second_order_expires_the_first(shop, album, client):
    first = shop.order(client, album, paid=False)
    second = shop.order(client, album, paid=False)
    first.refresh_from_db()
    assert first.payment_status == "canceled" and second.payment_status == "pending"


def test_second_order_after_payment_shows_the_first(shop, album, client):
    first = shop.order(client, album, paid=False)
    w.get_gateway().pay(first.payment.checkout_session_id)
    with pytest.raises(w.AlreadyPaid) as e:
        shop.order(client, album, paid=False)
    assert e.value.order == first and Order.objects.count() == 1


def test_refund_and_dispute_overlap(shop, album, client):
    order = shop.order(client, album)
    gw, sid = w.get_gateway(), order.payment.checkout_session_id
    gw.dispute(sid)
    w.set_manual_hold(order, True)
    assert w.sync_reversals(order.payment.pk).fulfillment_status == "suspended"
    assert w.set_manual_hold(order, False).fulfillment_status == "suspended"
    gw.refund(sid, 660)
    assert w.sync_reversals(order.payment.pk).fulfillment_status == "revoked"


def test_deleted_photo_stops_download_and_alerts(shop, album, client):
    order = shop.order(client, album)
    item = order.items.first()
    assert claim_download(item)
    w.delete_photo(item.photo)
    order.refresh_from_db()
    assert not claim_download(item)
    assert order.attention_reason == "photo_deleted"


def test_last_download_only_once(shop, album, client):
    item = shop.order(client, album).items.first()
    type(item.grant).objects.filter(pk=item.grant.pk).update(used_count=99)
    assert claim_download(item) and not claim_download(item)


def test_publish_needs_everything(shop, site):
    event = shop.event(status="draft")
    site.terms_text = ""
    site.save()
    with pytest.raises(w.PublishBlocked) as e:
        w.change_event_status(event, "published")
    assert len(e.value.reasons) == 2


def test_unknown_transition_is_an_error(shop):
    with pytest.raises(InvalidTransition):
        move(shop.event(status="purged"), "status", "published", type(shop.event()).TRANSITIONS)


@pytest.mark.django_db(transaction=True)
def test_mail_is_sent_with_a_working_link(shop, album, client, run_jobs):
    order = shop.order(client, album)
    run_jobs()
    assert [m.to for m in mail.outbox] == [["buyer@example.com"]]
    assert "/o/" in mail.outbox[0].body and order.number in mail.outbox[0].body
