from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app

from .models import Payment, WebhookEvent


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


@app.periodic(cron="*/10 * * * *")
@app.task(name="reconcile_open_payments", queueing_lock="reconcile_open_payments")
def reconcile_open_payments(timestamp=None):
    """通知が届かなかった時の定期照合。1件の失敗で止めない。"""
    from photosales import workflows

    errors = []
    for sid in Payment.objects.filter(status="open").values_list("checkout_session_id", flat=True):
        try:
            workflows.settle_payment(sid)
        except Exception as exc:
            errors.append(f"{sid}: {type(exc).__name__}")
    if errors:
        raise RuntimeError(f"{len(errors)}件を照合できなかった: {errors[:3]}")
