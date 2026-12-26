"""保存期限の処理と、保管期間を過ぎた記録の削除。期限内のものを消さないことも確かめる。"""

from datetime import timedelta

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from photosales import retention
from photosales import workflows as w
from photosales.access.models import AccessAttempt
from photosales.catalog.models import DeletionRequest, Event
from photosales.core import audit, storage
from photosales.core.models import AuditLog
from photosales.delivery.models import DownloadGrant
from photosales.ordering.models import EmailMessage, Order
from photosales.payment.models import Payment, WebhookEvent

pytestmark = pytest.mark.django_db
DAY = timedelta(days=1)


@pytest.fixture
def bucket(monkeypatch):
    """保存先の代わり。残っているファイルの名前の集合。"""
    files = set()
    monkeypatch.setattr(storage, "delete", lambda *keys: files.difference_update(keys))
    monkeypatch.setattr(storage, "list_keys", lambda prefix: iter(sorted(k for k in files if k.startswith(prefix))))
    return files


@pytest.fixture
def album(shop, bucket):
    """保存期限を過ぎていないイベント。"""
    album = shop.album(shop.event())
    for photo in album.photos.all():
        base = f"{photo.event_id}/{photo.pk}"
        photo.upload_key, photo.original_key = f"upload/{base}", f"original/{base}/1.jpg"
        for name in ("delivery", "preview", "thumb"):
            setattr(photo, f"{name}_key", f"derived/{base}/1/{name}.jpg")
        photo.save()
        bucket |= {photo.upload_key, photo.original_key, photo.delivery_key, photo.preview_key, photo.thumb_key}
    return album


def expire(event, *, grants=True):
    now = timezone.now()
    Event.objects.filter(pk=event.pk).update(sales_end_at=now - 2 * DAY, purge_after=now - DAY)
    if grants:
        DownloadGrant.objects.filter(order_item__order__event=event).update(expires_at=now - DAY)


def status(event):
    return Event.objects.get(pk=event.pk).status


# --- 保存期限 ---

def test_expired_event_is_purged_but_rows_remain(shop, album, client, bucket):
    order = shop.order(client, album)
    event = album.event
    bucket |= {f"derived/{event.pk}/orphan/thumb.jpg", "derived/other/1.jpg"}
    expire(event)
    w.purge_expired_events()  # 販売中のまま期限を過ぎた
    event.refresh_from_db()
    assert event.status == "purged" and event.purged_at
    assert bucket == {"derived/other/1.jpg"}
    photos = list(event.photos.all())
    assert len(photos) == 3 and order.items.count() == 2
    for p in photos:
        assert p.files_purged_at and p.visibility == "deleted" and p.original_filename == ""
        assert not any([p.upload_key, p.original_key, p.delivery_key, p.preview_key, p.thumb_key])
    order.refresh_from_db()
    assert order.attention_reason is None and order.payment_status == "paid"
    assert AuditLog.objects.filter(action="event_purged", target_id=str(event.pk)).count() == 1
    w.purge_expired_events()
    assert client.get(reverse("order_detail", args=[order.number])).status_code == 200


def test_event_before_deadline_is_kept(shop, album, bucket):
    before = set(bucket)
    Event.objects.filter(pk=album.event_id).update(status="closed", sales_end_at=timezone.now() - DAY)
    w.purge_expired_events()
    assert status(album.event) == "closed" and bucket == before


@pytest.mark.parametrize("payment_status", ["paid", "refund_pending"])
def test_live_download_right_blocks_purge(shop, album, client, bucket, payment_status):
    """必ず書くテスト8番。"""
    order, before = shop.order(client, album), set(bucket)
    if payment_status == "refund_pending":
        w.get_gateway().refund(order.payment.checkout_session_id, order.total, "pending")
        w.sync_reversals(order.payment.pk)
    expire(album.event, grants=False)
    w.purge_expired_events()
    assert status(album.event) == "closed" and bucket == before
    expire(album.event)
    w.purge_expired_events()
    assert status(album.event) == "purged" and not bucket


def test_refunded_order_does_not_block_purge(shop, album, client):
    order = shop.order(client, album)
    w.get_gateway().refund(order.payment.checkout_session_id, order.total)
    w.sync_reversals(order.payment.pk)
    expire(album.event, grants=False)
    w.purge_expired_events()
    assert status(album.event) == "purged"


def test_unsettled_orders_block_purge(shop, album, client, bucket):
    order, before = shop.order(client, album, paid=False), set(bucket)
    expire(album.event)
    w.purge_expired_events()
    assert status(album.event) == "closed" and bucket == before
    sid = order.payment.checkout_session_id
    w.get_gateway().pay(sid, amount_total=1)  # 金額が合わず、写真を渡していない
    w.settle_payment(sid)
    w.purge_expired_events()
    assert status(album.event) == "closed" and bucket == before
    w.resolve_attention(order)
    w.purge_expired_events()
    assert status(album.event) == "purged"


def test_purge_resumes_after_failure(shop, album, bucket, monkeypatch):
    other = shop.album(shop.event("別"), photos=1)
    expire(album.event)
    expire(other.event)
    broken = album.photos.all()[1].original_key
    remove = storage.delete

    def fail(*keys):
        if broken in keys:
            raise OSError("つながらない")
        remove(*keys)

    with monkeypatch.context() as m:
        m.setattr(storage, "delete", fail)
        with pytest.raises(w.PurgeIncomplete):
            w.purge_expired_events()
    assert status(album.event) == "purging" and status(other.event) == "purged"
    assert album.photos.filter(files_purged_at=None).count() == 1 and broken in bucket
    # 始めた後に期限を延ばしても、中途半端なまま残さない
    Event.objects.filter(pk=album.event_id).update(purge_after=timezone.now() + DAY)
    w.purge_expired_events()
    assert status(album.event) == "purged" and not bucket


def test_event_is_not_purged_while_files_remain(shop, album, bucket, monkeypatch):
    expire(album.event)
    monkeypatch.setattr(storage, "delete", lambda *keys: None)  # 成功と答えるのに消えない
    with pytest.raises(w.PurgeIncomplete):
        w.purge_expired_events()
    assert status(album.event) == "purging"


def test_abandoned_order_is_canceled(shop, album, client):
    old, new = (shop.order(client, shop.album(shop.event(n)), paid=False) for n in ("古い", "新しい"))
    Payment.objects.filter(order__in=[old, new]).update(status="creating", checkout_session_id=None)
    Payment.objects.filter(order=old).update(created_at=timezone.now() - timedelta(minutes=61))
    w.fail_abandoned_payments()
    assert [Order.objects.get(pk=o.pk).payment_status for o in (old, new)] == ["canceled", "pending"]


# --- 記録 ---

def aged(model, pk, field, age):
    model.objects.filter(pk=pk).update(**{field: timezone.now() - age})


def test_buyer_address_is_forgotten_a_year_after_deadline(shop, client):
    old, recent, mixed = (shop.order(client, shop.album(shop.event(n)), email=f"{n}@example.com") for n in "abc")
    aged(DownloadGrant, None, "expires_at", DAY)
    for order, ages in ((old, [366, 366]), (recent, [364, 364]), (mixed, [364, 400])):
        for item, age in zip(order.items.all(), ages, strict=True):
            aged(DownloadGrant, item.grant.pk, "expires_at", age * DAY)
    retention.purge_old_records()
    kept = dict(Order.objects.values_list("pk", "buyer_email"))
    assert kept == {old.pk: None, recent.pk: "b@example.com", mixed.pk: "c@example.com"}
    assert dict(EmailMessage.objects.values_list("order_id", "to_email")) == kept


def test_buyer_address_of_orders_without_grants(shop, client):
    canceled, recent, pending, unmatched = (
        shop.order(client, shop.album(shop.event(n)), paid=False) for n in "abcd"
    )
    for order in (canceled, recent):
        w.get_gateway().expire_session(order.payment.checkout_session_id)
        w.settle_payment(order.payment.checkout_session_id)
    w.get_gateway().pay(unmatched.payment.checkout_session_id, amount_total=1)
    w.settle_payment(unmatched.payment.checkout_session_id)
    for order, days in ((canceled, 366), (recent, 364), (pending, 366), (unmatched, 366)):
        aged(Order, order.pk, "created_at", days * DAY)
    retention.purge_old_records()
    assert set(Order.objects.filter(buyer_email=None)) == {canceled}
    assert Order.objects.count() == 4


def test_deletion_request_text_is_cleared(shop, operator):
    photo = shop.album(shop.event(), photos=1).photos.get()
    rows = [DeletionRequest.objects.create(photo=photo, contact="a@example.com", reason=str(i)) for i in range(3)]
    for row, days in zip(rows[:2], (366, 364), strict=True):
        w.close_deletion_request(row, "done", operator)
        aged(DeletionRequest, row.pk, "handled_at", days * DAY)
    aged(DeletionRequest, rows[2].pk, "created_at", 800 * DAY)  # 未対応は、古くても消さない
    retention.purge_old_records()
    values = [(r.contact, r.reason) for r in DeletionRequest.objects.order_by("pk")]
    assert values == [(None, ""), ("a@example.com", "1"), ("a@example.com", "2")]


@pytest.mark.parametrize(("model", "make", "days"), [
    (AuditLog, lambda event, n: audit.record("event_changed", event), 365),
    (AccessAttempt, lambda event, n: AccessAttempt.objects.create(ip_hmac=b"a", device_hmac=b"b", succeeded=False), 1),
    (WebhookEvent, lambda event, n: WebhookEvent.objects.create(
        provider_event_id=str(n), type="refund.created", object_id="re_1", livemode=False), 90),
])
def test_old_logs_are_deleted_and_recent_ones_kept(shop, model, make, days):
    event = shop.event()
    old, recent = make(event, 1), make(event, 2)
    aged(model, old.pk, "created_at", days * DAY + timedelta(minutes=5))
    aged(model, recent.pk, "created_at", days * DAY - timedelta(minutes=5))
    retention.purge_old_records()
    assert list(model.objects.values_list("pk", flat=True)) == [recent.pk]


# --- 定期処理として動く ---

@pytest.mark.django_db(transaction=True)
def test_daily_jobs_run_in_a_worker(shop, album, client, run_jobs, bucket):
    from photosales.core import tasks

    expire(album.event)
    aged(AuditLog, audit.record("event_changed", album.event).pk, "created_at", 366 * DAY)
    tasks.purge_expired_events.defer()
    tasks.purge_old_records.defer()
    run_jobs()
    assert status(album.event) == "purged" and not AuditLog.objects.filter(action="event_changed").exists()
    with connection.cursor() as c:
        c.execute("select task_name, status::text from procrastinate_jobs where task_name like 'purge%'")
        assert sorted(c.fetchall()) == [("purge_expired_events", "succeeded"), ("purge_old_records", "succeeded")]


def test_after_purge_buyer_sees_expired_and_operator_cannot_extend(shop, client, operator):
    """期限が過ぎてから消えた写真は「期限切れ」。期限だけを延ばして、使えない案内を送らない。"""
    from datetime import timedelta

    from django.utils import timezone

    from photosales import workflows
    from photosales.catalog.models import Photo
    from photosales.delivery.models import DownloadGrant
    from photosales.delivery.services import EXPIRED, PHOTO_DELETED, grant_state

    order = shop.order(client, shop.album(shop.event()), count=2)
    now = timezone.now()
    DownloadGrant.objects.update(expires_at=now - timedelta(days=1))
    first, second = order.items.select_related("photo", "grant", "order")
    Photo.objects.filter(pk=first.photo_id).update(visibility="deleted", deleted_at=now, thumb_key=None, files_purged_at=now)
    Photo.objects.filter(pk=second.photo_id).update(visibility="deleted", deleted_at=now - timedelta(days=2))
    states = [grant_state(i) for i in order.items.select_related("photo", "grant", "order")]
    assert states == [EXPIRED, PHOTO_DELETED]
    assert client.get(f"/orders/{order.number}/").status_code == 200
    workflows.extend_grants(order, days=30, reset_count=True)
    assert not DownloadGrant.objects.filter(expires_at__gt=now).exists()


@pytest.mark.parametrize("path", ["/o/SECRET", "/%6F/SECRET", "/o%2FSECRET", "/O/SECRET?x=1"])
def test_token_is_hidden_in_every_spelling(path):
    from photosales.core.logs import hide_tokens

    assert "SECRET" not in hide_tokens(f'"GET {path} HTTP/1.1" 302')


# --- 準備中のまま期限を過ぎたイベント ---

def test_expired_draft_is_purged(shop, album, bucket):
    Event.objects.filter(pk=album.event_id).update(status="draft")
    fresh = shop.event("準備中の会", status="draft")
    w.purge_expired_events()
    assert status(album.event) == "draft" and bucket  # 期限の前は消さない
    expire(album.event)
    w.purge_expired_events()
    assert status(album.event) == "purged" and not bucket
    assert status(fresh) == "draft"
    assert AuditLog.objects.filter(action="event_purged", target_id=str(album.event_id)).exists()


def test_draft_extended_just_before_the_purge_is_kept(album, bucket):
    Event.objects.filter(pk=album.event_id).update(status="draft")
    stale = Event.objects.get(pk=album.event_id)
    stale.purge_after = timezone.now() - DAY  # 一覧を読んだ後に、運営者が期限を延ばした
    assert w.purge_event(stale) is False
    assert status(album.event) == "draft" and bucket
