from datetime import timedelta

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP
from django.core import mail
from django.db import connection
from django.utils import timezone
from procrastinate.contrib.django.models import ProcrastinateJob

from photosales import workflows as w
from photosales.catalog.models import Photo
from photosales.core import storage
from photosales.core import tasks as core_tasks
from photosales.imaging import tasks
from photosales.payment.models import WebhookEvent
from photosales.payment.tasks import process_webhook

pytestmark = pytest.mark.django_db


def test_only_old_unsent_uploads_are_discarded(shop, monkeypatch):
    monkeypatch.setattr(storage, "delete", lambda *keys: None)
    album = shop.album(shop.event(), photos=3)
    old, new, ready = album.photos.all()
    Photo.objects.filter(pk__in=[old.pk, new.pk]).update(processing_status="uploading", visibility="hidden")
    Photo.objects.filter(pk__in=[old.pk, ready.pk]).update(created_at=timezone.now() - timedelta(hours=25))
    tasks.discard_unsent_photos()
    assert set(album.photos.all()) == {new, ready}


def test_stuck_photo_is_queued_again(shop):
    photo = shop.photo(shop.album(shop.event(), photos=0), "hidden")
    Photo.objects.filter(pk=photo.pk).update(
        processing_status="processing", processing_started_at=timezone.now() - timedelta(minutes=16)
    )
    tasks.requeue_stuck_photos()
    photo.refresh_from_db()
    assert photo.processing_status == "queued"


def test_ended_event_is_closed(shop):
    ended, live = shop.event(ends_in=timedelta(minutes=-1)), shop.event("別")
    tasks.close_ended_events()
    ended.refresh_from_db()
    live.refresh_from_db()
    assert (ended.status, live.status) == ("closed", "published")


def test_no_new_order_while_old_checkout_may_be_payable(shop, client, monkeypatch):
    album = shop.album(shop.event())
    shop.order(client, album, paid=False)
    monkeypatch.setattr(type(w.get_gateway()), "expire_session", lambda *a: 1 / 0)
    with pytest.raises(w.CheckoutUnavailable):
        shop.order(client, album, paid=False)
    assert album.event.orders.count() == 1


def test_totp_secret_is_encrypted_in_db(operator):
    TOTP.activate(operator, "JBSWY3DPEHPK3PXP")
    row = Authenticator.objects.get(user=operator, type="totp")
    assert "JBSWY3DPEHPK3PXP" not in str(row.data)


def test_photo_that_keeps_stopping_the_worker_is_given_up(shop):
    photo = shop.photo(shop.album(shop.event(), photos=0), "hidden")
    Photo.objects.filter(pk=photo.pk).update(
        processing_status="processing", processing_started_at=timezone.now() - timedelta(minutes=16), attempts=3
    )
    tasks.requeue_stuck_photos()
    photo.refresh_from_db()
    assert photo.processing_status == "failed" and photo.error_message == "処理できませんでした"


# --- 落ちたワーカー ---

def leave_doing(task_name, *, silent_for, attempts=0):
    """ワーカーがジョブを実行中のまま、silent_for秒前から生存を知らせていない状態。"""
    with connection.cursor() as c:
        c.execute(
            "insert into procrastinate_workers (last_heartbeat) values (now() - make_interval(secs => %s)) returning id",
            [silent_for],
        )
        c.execute(
            "update procrastinate_jobs set status = 'doing', worker_id = %s, attempts = %s where task_name = %s",
            [c.fetchone()[0], attempts, task_name],
        )
        assert c.rowcount


def job_status(task_name):
    return ProcrastinateJob.objects.filter(task_name=task_name).values_list("status", flat=True).get()


@pytest.mark.django_db(transaction=True)
def test_mail_left_by_a_dead_worker_is_sent(shop, client, run_jobs):
    """必ず書くテスト13番。"""
    shop.order(client, shop.album(shop.event()))
    leave_doing("send_email", silent_for=600)
    run_jobs()
    assert not mail.outbox
    core_tasks.requeue_stalled_jobs()
    run_jobs()
    assert len(mail.outbox) == 1 and job_status("send_email") == "succeeded"
    core_tasks.requeue_stalled_jobs()
    run_jobs()
    assert len(mail.outbox) == 1


@pytest.mark.django_db(transaction=True)
def test_requeue_runs_in_a_worker(shop, client, run_jobs):
    shop.order(client, shop.album(shop.event()))
    leave_doing("send_email", silent_for=600)
    core_tasks.requeue_stalled_jobs.defer()
    run_jobs()
    assert len(mail.outbox) == 1 and job_status("requeue_stalled_jobs") == "succeeded"


@pytest.mark.parametrize(("silent_for", "attempts", "after"), [(5, 0, "doing"), (600, 0, "todo"), (600, 10, "failed")])
def test_only_dead_workers_jobs_are_requeued(shop, client, silent_for, attempts, after):
    shop.order(client, shop.album(shop.event()))
    leave_doing("send_email", silent_for=silent_for, attempts=attempts)
    core_tasks.requeue_stalled_jobs()
    assert job_status("send_email") == after


def test_waiting_webhooks_are_registered_again(db):
    def event(n, age=20, **values):
        row = WebhookEvent.objects.create(
            provider_event_id=str(n), type="refund.created", object_id="re", livemode=False, **values
        )
        WebhookEvent.objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=age))
        return row.pk

    lost, failed = event(1), event(2, status="failed", attempts=5)
    event(3, age=5)
    event(4, status="processed")
    event(5, status="failed", attempts=20)
    busy = event(6)
    process_webhook.defer(event_id=busy)
    core_tasks.requeue_stalled_jobs()
    core_tasks.requeue_stalled_jobs()
    jobs = ProcrastinateJob.objects.filter(task_name="process_webhook")
    assert sorted(j.args["event_id"] for j in jobs) == [lost, failed, busy]
    assert WebhookEvent.objects.get(pk=failed).status == "received"
