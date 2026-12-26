import json

import stripe
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import WebhookEvent
from .tasks import process_webhook

HANDLED = {
    "checkout.session.completed",
    "checkout.session.expired",
    "refund.created",
    "refund.updated",
    "refund.failed",
    "charge.dispute.created",
    "charge.dispute.updated",
    "charge.dispute.closed",
}


def _read(event):
    """使う項目だけを取り出す。(種類, 本番か, 通知のID, 対象のID)。足りない・型が違う時はValueError。"""
    try:
        kind, livemode = event["type"], event["livemode"]
        if not (isinstance(kind, str) and isinstance(livemode, bool)):
            raise ValueError
        if kind not in HANDLED:
            return kind, livemode, None, None
        ids = event["id"], event["data"]["object"]["id"]
    except (KeyError, TypeError) as exc:
        raise ValueError from exc
    if not all(isinstance(i, str) and 0 < len(i) <= 255 for i in ids):
        raise ValueError
    return kind, livemode, *ids


@csrf_exempt
@require_POST
def stripe_webhook(request):
    try:
        stripe.WebhookSignature.verify_header(
            request.body.decode(),
            request.headers.get("Stripe-Signature", ""),
            settings.STRIPE_WEBHOOK_SECRET,
            tolerance=300,
        )
        kind, livemode, event_id, object_id = _read(json.loads(request.body))
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse(status=400)
    if livemode != settings.STRIPE_LIVEMODE or kind not in HANDLED:
        return HttpResponse(status=200)
    # 通知の保存と処理ジョブの登録も、両方起きるか両方起きないかにする
    with transaction.atomic():
        row, created = WebhookEvent.objects.get_or_create(
            provider_event_id=event_id,
            defaults={"type": kind, "object_id": object_id, "livemode": livemode},
        )
        if created:
            process_webhook.defer(event_id=row.pk)
    return HttpResponse(status=200)
