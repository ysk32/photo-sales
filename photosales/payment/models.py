import uuid

from django.db import models

from photosales.core.models import TimestampedModel, one_of
from photosales.ordering.models import Order


class Payment(TimestampedModel):
    STATUSES = [
        ("creating", "作成中"), ("open", "支払い画面を表示"), ("succeeded", "支払い済み"),
        ("expired", "期限切れ"), ("failed", "作成失敗"),
    ]
    TRANSITIONS = {
        "creating": {"open", "failed", "succeeded", "expired"},
        "open": {"succeeded", "expired"},
    }

    order = models.OneToOneField(Order, models.PROTECT, related_name="payment", verbose_name="注文")
    provider = models.CharField(max_length=20, default="stripe")
    checkout_session_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    payment_intent_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True)
    status = models.CharField("状態", max_length=20, choices=STATUSES, default="creating")
    amount = models.PositiveIntegerField("金額")
    currency = models.CharField(max_length=3, default="JPY")
    livemode = models.BooleanField("本番環境", default=False)
    # 返金の取り直しが重なった時、古い情報での上書きを防ぐ
    sync_version = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField("支払い画面の期限", null=True, blank=True)
    succeeded_at = models.DateTimeField("支払日時", null=True, blank=True)
    last_synced_at = models.DateTimeField("最後に照合した日時", null=True, blank=True)

    class Meta:
        db_table = "payments"
        verbose_name = verbose_name_plural = "支払い"
        constraints = [one_of("status", ["creating", "open", "succeeded", "expired", "failed"], "payment_status")]


class Refund(TimestampedModel):
    payment = models.ForeignKey(Payment, models.PROTECT, related_name="refunds")
    provider_refund_id = models.CharField(max_length=255, unique=True)
    amount = models.PositiveIntegerField("金額")
    status = models.CharField("状態", max_length=20)

    class Meta:
        db_table = "refunds"
        verbose_name = verbose_name_plural = "返金"
        constraints = [
            one_of("status", ["pending", "requires_action", "succeeded", "failed", "canceled"], "refund_status"),
            models.CheckConstraint(condition=models.Q(amount__gte=1), name="refund_amount"),
        ]


class Dispute(TimestampedModel):
    payment = models.ForeignKey(Payment, models.PROTECT, related_name="disputes")
    provider_dispute_id = models.CharField(max_length=255, unique=True)
    status = models.CharField("状態", max_length=40)
    closed_at = models.DateTimeField("終了日時", null=True, blank=True)

    class Meta:
        db_table = "disputes"
        verbose_name = verbose_name_plural = "異議申立て"


class WebhookEvent(TimestampedModel):
    STATUSES = [("received", "処理待ち"), ("processed", "処理済み"), ("ignored", "対象外"), ("failed", "失敗")]

    provider_event_id = models.CharField("通知ID", max_length=255, unique=True)
    type = models.CharField("種類", max_length=100)
    object_id = models.CharField("対象", max_length=255)
    livemode = models.BooleanField("本番環境")
    status = models.CharField("状態", max_length=20, choices=STATUSES, default="received")
    attempts = models.PositiveSmallIntegerField("試した回数", default=0)
    processed_at = models.DateTimeField("処理日時", null=True, blank=True)
    last_error = models.TextField("エラー", null=True, blank=True)

    class Meta:
        db_table = "webhook_events"
        verbose_name = verbose_name_plural = "Stripeからの通知"
        ordering = ["-created_at"]
        constraints = [one_of("status", ["received", "processed", "ignored", "failed"], "webhook_status")]
