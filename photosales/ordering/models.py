from django.db import models
from django.db.models import F, Q

from photosales.access.models import AccessCode
from photosales.catalog.models import Event, Photo, Product
from photosales.core.models import CreatedModel, TimestampedModel, one_of


class Order(TimestampedModel):
    PAYMENT = [
        ("pending", "支払い待ち"), ("paid", "支払い済み"), ("refund_pending", "返金の処理中"),
        ("refunded", "返金済み"), ("charged_back", "異議申立てで取消"), ("canceled", "未払いで終了"),
    ]
    FULFILLMENT = [
        ("unfulfilled", "未提供"), ("fulfilled", "提供中"), ("suspended", "停止中"), ("revoked", "終了"),
    ]
    ATTENTION = [
        ("payment_mismatch", "支払い内容が注文と一致しない"), ("photo_deleted", "購入済みの写真が削除された"),
        ("refund_failed", "返金に失敗した"), ("partial_refund", "一部だけ返金された"),
        ("dispute", "異議申立てを受けた"),
    ]
    PAYMENT_TRANSITIONS = {
        "pending": {"paid", "canceled"},
        "paid": {"refund_pending", "refunded", "charged_back"},
        "refund_pending": {"refunded", "paid", "charged_back"},
    }
    FULFILLMENT_TRANSITIONS = {
        "unfulfilled": {"fulfilled", "revoked"},
        "fulfilled": {"suspended", "revoked"},
        "suspended": {"fulfilled", "revoked"},
    }

    number = models.CharField("注文番号", max_length=20, unique=True)
    event = models.ForeignKey(Event, models.PROTECT, related_name="orders", verbose_name="イベント")
    buyer_email = models.EmailField("購入者のメール", max_length=254, null=True, blank=True)
    total = models.PositiveIntegerField("合計（税込）")
    tax_amount = models.PositiveIntegerField("うち消費税")
    shipping_fee = models.PositiveIntegerField("送料", default=0)
    currency = models.CharField(max_length=3, default="JPY")
    seller_name = models.CharField("事業者名（注文時）", max_length=100)
    invoice_number = models.CharField("登録番号（注文時）", max_length=14, null=True, blank=True)
    confirmation = models.JSONField("最終確認で見せた条件", default=dict)
    payment_status = models.CharField("支払い", max_length=20, choices=PAYMENT, default="pending")
    fulfillment_status = models.CharField("提供", max_length=20, choices=FULFILLMENT, default="unfulfilled")
    manual_hold = models.BooleanField("運営者による停止", default=False)
    attention_reason = models.CharField("要対応", max_length=50, choices=ATTENTION, null=True, blank=True)
    paid_at = models.DateTimeField("支払日時", null=True, blank=True)
    fulfilled_at = models.DateTimeField("提供日時", null=True, blank=True)

    class Meta:
        db_table = "orders"
        verbose_name = verbose_name_plural = "注文"
        ordering = ["-created_at"]
        constraints = [
            one_of(
                "payment_status",
                ["pending", "paid", "refund_pending", "refunded", "charged_back", "canceled"],
                "order_payment_status",
            ),
            one_of(
                "fulfillment_status", ["unfulfilled", "fulfilled", "suspended", "revoked"],
                "order_fulfillment_status",
            ),
            models.CheckConstraint(
                condition=~Q(payment_status__in=["pending", "canceled"]) | Q(fulfillment_status="unfulfilled"),
                name="order_unpaid_is_unfulfilled",
            ),
            models.CheckConstraint(condition=Q(total__gte=50), name="order_total_min"),
        ]
        indexes = [
            models.Index(fields=["event", "created_at"]),
            models.Index(fields=["buyer_email"]),
            models.Index(fields=["payment_status"]),
            models.Index(
                fields=["attention_reason"], condition=Q(attention_reason__isnull=False), name="order_attention"
            ),
        ]

    def __str__(self):
        return self.number


class OrderItem(CreatedModel):
    order = models.ForeignKey(Order, models.PROTECT, related_name="items", verbose_name="注文")
    photo = models.ForeignKey(Photo, models.PROTECT, related_name="order_items", verbose_name="写真")
    access_code = models.ForeignKey(
        AccessCode, models.PROTECT, null=True, blank=True, verbose_name="使ったコード"
    )
    product = models.ForeignKey(Product, models.PROTECT, verbose_name="商品")
    product_name = models.CharField("商品名", max_length=100)
    photo_number = models.PositiveIntegerField("写真番号")
    unit_price = models.PositiveIntegerField("単価（税込）")
    tax_rate_bp = models.PositiveSmallIntegerField("税率（1万分率）")
    quantity = models.PositiveSmallIntegerField("数量", default=1)
    line_total = models.PositiveIntegerField("小計")

    class Meta:
        db_table = "order_items"
        verbose_name = verbose_name_plural = "注文の明細"
        ordering = ["photo_number", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(line_total=F("unit_price") * F("quantity")), name="order_item_line_total"
            ),
            models.UniqueConstraint(fields=["order", "photo", "product"], name="order_item_unique"),
        ]

    @property
    def tag(self):
        return f"{self.photo_number:04d}"


class OrderLink(CreatedModel):
    order = models.ForeignKey(Order, models.PROTECT, related_name="links")
    token_hash = models.BinaryField(unique=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "order_links"


class EmailMessage(TimestampedModel):
    """送ったメールの記録。本文とリンクは保存しない。"""

    KINDS = [
        ("order_paid", "購入のお知らせ"), ("link_resent", "リンクの再送"),
        ("refunded", "返金のお知らせ"), ("operator_alert", "運営者への通知"),
    ]
    STATUSES = [("queued", "送信待ち"), ("sent", "送信済み"), ("failed", "失敗")]

    order = models.ForeignKey(
        Order, models.PROTECT, null=True, blank=True, related_name="emails", verbose_name="注文"
    )
    kind = models.CharField("種類", max_length=20, choices=KINDS)
    to_email = models.EmailField("宛先", max_length=254, null=True, blank=True)
    status = models.CharField("状態", max_length=20, choices=STATUSES, default="queued")
    attempts = models.PositiveSmallIntegerField("試した回数", default=0)
    last_error = models.TextField("エラー", null=True, blank=True)

    class Meta:
        db_table = "email_messages"
        verbose_name = verbose_name_plural = "メール"
        ordering = ["-created_at"]
        constraints = [
            one_of("kind", ["order_paid", "link_resent", "refunded", "operator_alert"], "email_kind"),
            one_of("status", ["queued", "sent", "failed"], "email_status"),
            models.UniqueConstraint(fields=["order"], condition=Q(kind="order_paid"), name="email_one_order_paid"),
        ]
