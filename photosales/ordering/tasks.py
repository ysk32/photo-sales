from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count
from django.template.loader import render_to_string
from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app

from photosales.catalog.models import DeletionRequest
from photosales.core.models import SiteSettings, StorageUsage

from .links import create_link
from .models import EmailMessage, Order
from .services import ADDRESS_CHANGED, NOT_SENT


@app.task(name="send_email", retry=RetryStrategy(max_attempts=5, exponential_wait=5))
def send_email(message_id):
    """templates/mail/{kind}.txt を送る。1行目が件名。

    送信後、sentを書く前に落ちると再送になる（少なくとも1回は送る方式）。
    宛先が注文の今の宛先と違うメールは、リンクを作らず、送らない。
    """
    with transaction.atomic():
        # 宛先の訂正と順番を付ける。ロックは注文 → メールの順
        order_id = EmailMessage.objects.values_list("order_id", flat=True).get(pk=message_id)
        order = Order.objects.select_for_update().get(pk=order_id) if order_id else None
        message = EmailMessage.objects.select_for_update().get(pk=message_id)
        stopped = message.status == "failed" and (message.last_error or "").startswith(NOT_SENT)
        if message.status == "sent" or stopped or not message.to_email:
            return
        if order and message.to_email != order.buyer_email:
            message.status, message.last_error = "failed", ADDRESS_CHANGED
            message.save()
            return
        context = {"order": order, "site": SiteSettings.load(), "site_url": settings.SITE_URL}
        if message.kind in ("order_paid", "link_resent"):
            context["link"] = f"{settings.SITE_URL}/o/{create_link(order)}"
        message.status, message.last_error = "queued", None
        message.attempts += 1
        message.save()
    if order:
        context["items"] = order.items.select_related("grant")
        # 削除した写真や取り消したDL権の期限を、使える期限として案内しない
        usable = order.items.filter(grant__revoked_at=None, grant__isnull=False)
        first = usable.exclude(photo__visibility="deleted").select_related("grant").first()
        context["grant"] = first.grant if first else None
    else:
        context |= _waiting_work()
    subject, _, body = render_to_string(f"mail/{message.kind}.txt", context).lstrip().partition("\n")
    try:
        send_mail(subject.strip(), body.lstrip("\n"), None, [message.to_email])
    except Exception as exc:
        # 送信中に止められた（宛先の訂正など）時は、その理由を残す
        EmailMessage.objects.filter(pk=message.pk).exclude(last_error__startswith=NOT_SENT).update(
            status="failed", last_error=type(exc).__name__, updated_at=timezone.now()
        )
        raise
    EmailMessage.objects.filter(pk=message.pk).update(status="sent", last_error=None, updated_at=timezone.now())


def _waiting_work():
    """運営者への通知に書く、対応待ちの件数。個人情報は入れない。"""
    labels = dict(Order.ATTENTION)
    orders = [
        (labels[reason], n)
        for reason, n in Order.objects.exclude(attention_reason=None).order_by()
        .values_list("attention_reason").annotate(n=Count("pk"))
    ]
    requests = DeletionRequest.objects.filter(status="received").count()
    usage = StorageUsage.objects.first()
    storage = usage.percent if usage and usage.current_level else None
    return {
        "storage_percent": storage, "attention": orders, "deletion_requests": requests, "now": timezone.now(),
        "total": sum(n for _, n in orders) + requests + (storage is not None),
    }
