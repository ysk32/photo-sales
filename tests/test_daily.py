"""1日1回の処理: 返金と異議申立ての照合、保存先の容量の確認。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core import mail
from django.utils import timezone

from photosales import workflows as w
from photosales.backoffice import dashboard
from photosales.core import storage
from photosales.core import tasks as core_tasks
from photosales.core.models import SiteSettings, StorageUsage
from photosales.devtools.models import DevSession
from photosales.ordering.models import EmailMessage
from photosales.payment.gateway import DisputeInfo, RefundInfo, StripeGateway
from photosales.payment.models import Dispute, Refund
from photosales.payment.tasks import reconcile_reversals

pytestmark = pytest.mark.django_db
GB = 1024**3


@pytest.fixture
def order(shop, client):
    return shop.order(client, shop.album(shop.event()))


def sid(order):
    return order.payment.checkout_session_id


# --- 返金と異議申立て ---

def test_missed_refund_is_picked_up(order):
    w.get_gateway().refund(sid(order), order.total)  # 通知は届かなかった
    reconcile_reversals()
    order.refresh_from_db()
    assert (order.payment_status, order.fulfillment_status) == ("refunded", "revoked")
    assert EmailMessage.objects.filter(order=order, kind="refunded").count() == 1


def test_missed_dispute_stops_downloads(order):
    w.get_gateway().dispute(sid(order))
    assert w.reconcile_reversals() == 1
    order.refresh_from_db()
    assert (order.fulfillment_status, order.attention_reason) == ("suspended", "dispute")


def test_resolved_attention_does_not_come_back(order):
    w.get_gateway().refund(sid(order), 330)
    assert w.reconcile_reversals() == 1
    order.refresh_from_db()
    assert order.attention_reason == "partial_refund"
    w.resolve_attention(order)
    assert w.reconcile_reversals() == 0
    order.refresh_from_db()
    assert order.attention_reason is None


@pytest.mark.parametrize("kind", ["refund", "dispute"])
def test_old_unfinished_reversal_is_still_followed(order, kind, monkeypatch):
    """31日より前に始まり、最近の一覧には出ないもの。"""
    gw = w.get_gateway()
    if kind == "refund":
        gw.refund(sid(order), order.total, "pending")
    else:
        gw.dispute(sid(order))
    w.sync_reversals(order.payment.pk)
    for name in ("recent_refunds", "recent_disputes"):
        monkeypatch.setattr(type(gw), name, lambda self, since: iter(()))
    assert w.reconcile_reversals() == 0  # まだ変わっていない

    session = DevSession.objects.get(pk=sid(order))
    changed = session.refunds if kind == "refund" else session.disputes
    changed[0]["status"] = "succeeded" if kind == "refund" else "lost"
    session.save()
    assert w.reconcile_reversals() == 1
    order.refresh_from_db()
    assert order.payment_status == ("refunded" if kind == "refund" else "charged_back")
    assert w.reconcile_reversals() == 0


def test_payments_of_other_services_are_ignored(order, monkeypatch):
    other = [("pi_other", RefundInfo("re_other", 500, "succeeded")), (None, RefundInfo("re_none", 1, "succeeded"))]
    monkeypatch.setattr(type(w.get_gateway()), "recent_refunds", lambda self, since: iter(other))
    assert w.reconcile_reversals() == 0
    assert not Refund.objects.exists()


def test_one_failure_does_not_stop_the_others(shop, client, monkeypatch):
    album = shop.album(shop.event())
    first, second = shop.order(client, album), shop.order(client, album)
    for order in (first, second):
        w.get_gateway().dispute(sid(order))
    real = w.sync_reversals
    monkeypatch.setattr(w, "sync_reversals", lambda pk: 1 / 0 if pk == first.payment.pk else real(pk))
    with pytest.raises(w.ReconcileIncomplete, match="1件"):
        w.reconcile_reversals()
    assert Dispute.objects.get().payment == second.payment


def test_stripe_is_asked_by_date_and_every_page_is_read(monkeypatch):
    asked = []

    def listing(rows):
        return SimpleNamespace(list=lambda p: asked.append(p) or SimpleNamespace(auto_paging_iter=lambda: iter(rows)))

    gw = StripeGateway.__new__(StripeGateway)
    gw.client = SimpleNamespace(v1=SimpleNamespace(
        refunds=listing([SimpleNamespace(id="re_1", amount=5, status="pending", payment_intent="pi_1")]),
        disputes=listing([SimpleNamespace(id="dp_1", status="lost", payment_intent="pi_2")]),
    ))
    since = timezone.now() - timedelta(days=30)
    assert list(gw.recent_refunds(since)) == [("pi_1", RefundInfo("re_1", 5, "pending"))]
    assert list(gw.recent_disputes(since)) == [("pi_2", DisputeInfo("dp_1", "lost"))]
    assert [p["created"]["gte"] for p in asked] == [int(since.timestamp())] * 2


# --- 容量 ---

@pytest.fixture
def used(monkeypatch, settings, site):
    settings.STORAGE_LIMIT_BYTES = 100 * GB

    def measure(gb):
        monkeypatch.setattr(storage, "usage", lambda: (int(gb * GB), 7))
        core_tasks.check_storage_usage()
        return EmailMessage.objects.filter(kind="operator_alert").count()

    return measure


def sent():
    """送り終えたことにする。待っている通知があると、1通にまとめられるため。"""
    EmailMessage.objects.update(status="sent", attempts=1)


def test_alert_once_per_level(used):
    assert used(79.9) == 0
    assert used(80) == 1
    sent()
    assert used(90) == 1  # 同じ段階では知らせない
    assert used(95) == 2
    sent()
    assert used(70) == 2  # 下回ったら
    assert used(81) == 3  # また知らせる
    assert StorageUsage.objects.get().files == 7


def test_no_limit_means_no_alert(used, settings):
    settings.STORAGE_LIMIT_BYTES = 0
    assert used(10_000) == 0
    assert StorageUsage.objects.get().percent is None


def test_alert_mail_and_dashboard_show_the_usage(used, run_jobs, client, operator):
    used(82.5)
    run_jobs()
    [message] = mail.outbox
    assert "上限の82%" in message.body and "1件" in message.subject and "今はありません" not in message.body
    first = dashboard.tasks()[0]
    assert (first["count"], first["unit"]) == (82, "%")


def test_usage_counts_every_page(monkeypatch):
    pages = [{"Contents": [{"Size": 3}, {"Size": 4}]}, {}, {"Contents": [{"Size": 5}]}]
    fake = SimpleNamespace(get_paginator=lambda name: SimpleNamespace(paginate=lambda **kw: iter(pages)))
    monkeypatch.setattr(storage, "internal", lambda: fake)
    assert storage.usage() == (12, 3)


def test_site_email_missing_does_not_break_the_check(used):
    SiteSettings.objects.update(email="")
    assert used(99) == 0
