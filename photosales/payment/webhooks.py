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
        event = json.loads(request.body)
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse(status=400)
    if event["livemode"] != settings.STRIPE_LIVEMODE or event["type"] not in HANDLED:
        return HttpResponse(status=200)
    # 通知の保存と処理ジョブの登録も、両方起きるか両方起きないかにする
    with transaction.atomic():
        row, created = WebhookEvent.objects.get_or_create(
            provider_event_id=event["id"],
            defaults={
                "type": event["type"],
                "object_id": event["data"]["object"]["id"],
                "livemode": event["livemode"],
            },
        )
        if created:
            process_webhook.defer(event_id=row.pk)
    return HttpResponse(status=200)
