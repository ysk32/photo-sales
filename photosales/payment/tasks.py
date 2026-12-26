from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app
from procrastinate.contrib.django.models import ProcrastinateJob

from .models import Payment, WebhookEvent

MAX_ATTEMPTS = 20  # 自動のやり直しの上限。これを超えたら運営者が管理画面で行う


@app.task(name="process_webhook", retry=RetryStrategy(max_attempts=5, exponential_wait=5))
def process_webhook(event_id):
    from photosales import workflows

    event = WebhookEvent.objects.get(pk=event_id)
    if event.status in ("processed", "ignored"):
        return
    event.attempts += 1
    try:
        event.status = workflows.handle_event(event)
        event.last_error = None
        event.processed_at = timezone.now()
    except Exception as exc:
        event.status = "failed"
        event.last_error = f"{type(exc).__name__}: {exc}"[:500]
        raise
    finally:
        event.save()


def requeue_webhooks():
    """処理されないまま残った通知を、もう一度登録する。手動でやり直せるよう、続けて失敗するものは諦める。"""
    now = timezone.now()
    waiting = ProcrastinateJob.objects.filter(task_name="process_webhook", status__in=["todo", "doing"])
    busy = set(waiting.values_list("args__event_id", flat=True))
    rows = WebhookEvent.objects.filter(
        status__in=["received", "failed"], updated_at__lt=now - timedelta(minutes=10),
        created_at__gt=now - timedelta(days=3), attempts__lt=MAX_ATTEMPTS,
    )
    count = 0
    for pk in rows.exclude(pk__in=busy).values_list("pk", flat=True):
        with transaction.atomic():
            event = WebhookEvent.objects.select_for_update().get(pk=pk)
            if event.status in ("received", "failed"):
                event.status = "received"
                event.save()
                process_webhook.defer(event_id=pk)
                count += 1
    return count


@app.periodic(cron="*/10 * * * *")
@app.task(name="reconcile_open_payments", queueing_lock="reconcile_open_payments")
def reconcile_open_payments(timestamp=None):
    """通知が届かなかった時の定期照合。1件の失敗で止めない。"""
    from photosales import workflows

    workflows.fail_abandoned_payments()
    errors = []
    for sid in Payment.objects.filter(status="open").values_list("checkout_session_id", flat=True):
        try:
            workflows.settle_payment(sid)
        except Exception as exc:
            errors.append(f"{sid}: {type(exc).__name__}")
    if errors:
        raise RuntimeError(f"{len(errors)}件を照合できなかった: {errors[:3]}")


@app.periodic(cron="10 19 * * *")  # 日本時間の4:10
@app.task(name="reconcile_reversals", queueing_lock="reconcile_reversals")
def reconcile_reversals(timestamp=None):
    """返金と異議申立ての通知が届かなかった時の定期照合。"""
    from photosales import workflows

    workflows.reconcile_reversals()
