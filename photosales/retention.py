"""保管期間を過ぎた記録の削除（docs/database.md 9）。期間を変える時は文書も直す。

注文・支払い・返金（8年3か月の案）は、専門家の確認が済むまで自動では消さない。
"""

from datetime import timedelta

from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from photosales.access.models import AccessAttempt
from photosales.catalog.models import DeletionRequest
from photosales.core.models import AuditLog
from photosales.delivery.models import DownloadGrant
from photosales.ordering.models import EmailMessage, Order
from photosales.payment.models import WebhookEvent

YEAR = timedelta(days=365)
WEBHOOK_DAYS = timedelta(days=90)
ATTEMPT_AGE = timedelta(hours=24)


def purge_old_records(now=None):
    """期限を過ぎた記録を消し、{種類: 件数} を返す。"""
    now = now or timezone.now()
    return {
        "buyer_emails": _forget_buyers(now - YEAR),
        "deletion_requests": DeletionRequest.objects.filter(
            status__in=["done", "rejected"], handled_at__lt=now - YEAR
        ).exclude(contact=None, reason="").update(contact=None, reason=""),
        "audit_logs": AuditLog.objects.filter(created_at__lt=now - YEAR).delete()[0],
        "access_attempts": AccessAttempt.objects.filter(created_at__lt=now - ATTEMPT_AGE).delete()[0],
        "webhook_events": WebhookEvent.objects.filter(created_at__lt=now - WEBHOOK_DAYS).delete()[0],
        # カートや注文を開く権限のほか、入力したメールアドレスが残ることがある
        "sessions": Session.objects.filter(expire_date__lt=now).delete()[0],
    }


@transaction.atomic
def _forget_buyers(limit):
    """DL期限の1年後に、購入者のメールアドレスを消す。注文の行は残す。

    DL権ができないまま終わった注文は、注文日から数える。支払い待ちと、写真を渡せていない注文は対象外。
    """
    grants = DownloadGrant.objects.filter(order_item__order=OuterRef("pk"))
    ended = Q(Exists(grants)) & ~Q(Exists(grants.filter(expires_at__gte=limit)))
    never = ~Q(Exists(grants)) & Q(
        payment_status__in=["canceled", "refunded", "charged_back"], created_at__lt=limit
    )
    ids = list(
        Order.objects.select_for_update().filter(ended | never)
        .filter(Q(buyer_email__isnull=False) | Exists(EmailMessage.objects.filter(order=OuterRef("pk")).exclude(to_email=None)))
        .order_by("pk").values_list("pk", flat=True)
    )
    EmailMessage.objects.filter(order__in=ids).update(to_email=None)
    return Order.objects.filter(pk__in=ids).update(buyer_email=None)
