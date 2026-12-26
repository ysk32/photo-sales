from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count
from django.template.loader import render_to_string
from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app

from photosales.core.models import SiteSettings

from .links import create_link
from .models import EmailMessage, Order


@app.task(name="send_email", retry=RetryStrategy(max_attempts=5, exponential_wait=5))
def send_email(message_id):
    """templates/mail/{kind}.txt を送る。1行目が件名。

    送信後、sentを書く前に落ちると再送になる（少なくとも1回は送る方式）。
    """
    message = EmailMessage.objects.select_related("order__event").get(pk=message_id)
    if message.status == "sent" or not message.to_email:
        return
    order = message.order
    context = {"order": order, "site": SiteSettings.load(), "site_url": settings.SITE_URL}
    with transaction.atomic():
        if message.kind in ("order_paid", "link_resent"):
            context["link"] = f"{settings.SITE_URL}/o/{create_link(order)}"
        message.attempts += 1
        message.save()
    if order:
        context["items"] = order.items.select_related("grant")
        first = order.items.filter(grant__isnull=False).select_related("grant").first()
        context["grant"] = first.grant if first else None
    else:
        waiting = Order.objects.exclude(attention_reason=None)
        context["attention_count"] = waiting.count()
        labels = dict(Order.ATTENTION)
        context["attention"] = [
            (labels[row["attention_reason"]], row["n"])
            for row in waiting.order_by().values("attention_reason").annotate(n=Count("pk"))
        ]
        context["now"] = timezone.now()
    subject, _, body = render_to_string(f"mail/{message.kind}.txt", context).lstrip().partition("\n")
    try:
        send_mail(subject.strip(), body.lstrip("\n"), None, [message.to_email])
    except Exception as exc:
        message.status = "failed"
        message.last_error = f"{type(exc).__name__}"[:500]
        message.save()
        raise
    message.status, message.last_error = "sent", None
    message.save()
