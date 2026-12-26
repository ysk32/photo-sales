import os
import time
import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from photosales.core.models import CreatedModel, TimestampedModel, one_of


def ulid():
    """時刻48ビット＋乱数80ビット。作成順に並ぶ。"""
    return uuid.UUID(bytes=int(time.time() * 1000).to_bytes(6, "big") + os.urandom(10))


class PriceList(TimestampedModel):
    name = models.CharField("名前", max_length=100)

    class Meta:
        db_table = "price_lists"
        verbose_name = verbose_name_plural = "価格表"

    def __str__(self):
        return self.name


class Product(TimestampedModel):
    price_list = models.ForeignKey(PriceList, models.PROTECT, related_name="products", verbose_name="価格表")
    kind = models.CharField("種類", max_length=20, default="download", choices=[("download", "ダウンロード")])
    name = models.CharField("商品名", max_length=100, default="ダウンロード版")
    price = models.PositiveIntegerField("税込価格（円）")
    tax_rate_bp = models.PositiveSmallIntegerField("税率（1万分率）", default=1000)
    is_active = models.BooleanField("販売中", default=True)

    class Meta:
        db_table = "products"
        verbose_name = verbose_name_plural = "商品"
        constraints = [
            one_of("kind", ["download"], "product_kind"),
            models.CheckConstraint(
                condition=Q(price__gte=50), name="product_price_min",
                violation_error_message="価格は50円以上にしてください",
            ),
            models.UniqueConstraint(
                fields=["price_list"], condition=Q(kind="download", is_active=True),
                name="product_one_active_download",
                violation_error_message="販売中のダウンロード商品は、価格表に1つだけです",
            ),
        ]

    def __str__(self):
        return f"{self.name}（{self.price:,}円）"


class EventQuerySet(models.QuerySet):
    def on_sale(self):
        """定期処理の遅れに左右されないよう、毎回時刻も見る。"""
        return self.filter(status="published", sales_end_at__gt=timezone.now())


class Event(TimestampedModel):
    STATUSES = [
        ("draft", "準備中"), ("published", "販売中"), ("closed", "販売終了"),
        ("purging", "写真を削除中"), ("purged", "写真を削除済み"),
    ]
    TRANSITIONS = {
        "draft": {"published", "purging"},
        "published": {"draft", "closed"},
        "closed": {"published", "purging"},
        "purging": {"purged"},
    }

    id = models.UUIDField(primary_key=True, default=ulid, editable=False)
    name = models.CharField("イベント名", max_length=200)
    shot_on = models.DateField("撮影日", null=True, blank=True)
    price_list = models.ForeignKey(PriceList, models.PROTECT, verbose_name="価格表")
    status = models.CharField("状態", max_length=20, choices=STATUSES, default="draft")
    sales_end_at = models.DateTimeField("販売終了")
    purge_after = models.DateTimeField("写真の保存期限")
    purged_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects = EventQuerySet.as_manager()

    class Meta:
        db_table = "events"
        verbose_name = verbose_name_plural = "イベント"
        ordering = ["-created_at"]
        constraints = [
            one_of("status", ["draft", "published", "closed", "purging", "purged"], "event_status"),
            models.CheckConstraint(
                condition=Q(purge_after__gte=F("sales_end_at")), name="event_purge_after_sales_end",
                violation_error_message="写真の保存期限は、販売終了より後にしてください",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def is_on_sale(self):
        return self.status == "published" and timezone.now() < self.sales_end_at

    @property
    def download_product(self):
        return self.price_list.products.filter(kind="download", is_active=True).first()


class Album(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=ulid, editable=False)
    event = models.ForeignKey(Event, models.PROTECT, related_name="albums", verbose_name="イベント")
    name = models.CharField("アルバム名", max_length=200, help_text="クラスや組など。個人名は入れない。")
    sort_order = models.IntegerField("並び順", default=0)

    class Meta:
        db_table = "albums"
        verbose_name = verbose_name_plural = "アルバム"
        ordering = ["sort_order", "id"]
        constraints = [models.UniqueConstraint(fields=["event", "name"], name="album_unique_name")]

    def __str__(self):
        return f"{self.event.name} / {self.name}"


class Photo(TimestampedModel):
    PROCESSING = [
        ("uploading", "送信中"), ("queued", "処理待ち"), ("processing", "処理中"),
        ("ready", "処理済み"), ("rejected", "対象外"), ("failed", "失敗"),
    ]
    VISIBILITY = [("hidden", "非公開"), ("visible", "公開"), ("deleted", "削除済み")]
    PROCESSING_TRANSITIONS = {
        "uploading": {"queued"},
        "queued": {"processing"},
        "processing": {"ready", "rejected", "queued", "failed"},
        "failed": {"queued"},
        "ready": {"queued"},
    }
    VISIBILITY_TRANSITIONS = {"hidden": {"visible", "deleted"}, "visible": {"hidden", "deleted"}}
    # 運営者に見せる失敗の理由
    ERRORS = {
        "not_jpeg": "JPEGではないため使えません",
        "too_large": "ファイルが大きすぎます",
        "too_many_pixels": "画素数が大きすぎます",
        "size_mismatch": "送信が途中で切れています",
        "broken": "画像を読み取れません",
        "storage": "保存先と通信できませんでした",
    }

    id = models.UUIDField(primary_key=True, default=ulid, editable=False)
    album = models.ForeignKey(Album, models.PROTECT, related_name="photos", verbose_name="アルバム")
    event = models.ForeignKey(Event, models.PROTECT, related_name="photos", verbose_name="イベント")
    number = models.PositiveIntegerField("写真番号")
    original_filename = models.CharField("元のファイル名", max_length=255, blank=True)
    upload_key = models.CharField(max_length=255, null=True, blank=True)
    original_key = models.CharField(max_length=255, null=True, blank=True)
    delivery_key = models.CharField(max_length=255, null=True, blank=True)
    preview_key = models.CharField(max_length=255, null=True, blank=True)
    thumb_key = models.CharField(max_length=255, null=True, blank=True)
    byte_size = models.PositiveBigIntegerField("大きさ（バイト）")
    width = models.PositiveIntegerField("幅", null=True, blank=True)
    height = models.PositiveIntegerField("高さ", null=True, blank=True)
    sha256 = models.BinaryField(null=True, blank=True)
    taken_at = models.DateTimeField("撮影日時", null=True, blank=True)
    processing_status = models.CharField("処理", max_length=20, choices=PROCESSING, default="uploading")
    visibility = models.CharField("公開", max_length=20, choices=VISIBILITY, default="hidden")
    error_code = models.CharField("失敗の理由", max_length=50, null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    files_purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "photos"
        verbose_name = verbose_name_plural = "写真"
        ordering = ["number"]
        constraints = [
            one_of(
                "processing_status",
                ["uploading", "queued", "processing", "ready", "rejected", "failed"], "photo_processing",
            ),
            one_of("visibility", ["hidden", "visible", "deleted"], "photo_visibility"),
            models.UniqueConstraint(fields=["event", "number"], name="photo_unique_number"),
            models.CheckConstraint(condition=Q(byte_size__gte=1), name="photo_byte_size"),
            models.CheckConstraint(
                condition=~Q(visibility="visible") | Q(processing_status="ready"), name="photo_visible_is_ready"
            ),
            models.CheckConstraint(
                condition=~Q(processing_status="ready")
                | Q(files_purged_at__isnull=False)
                | Q(delivery_key__isnull=False, preview_key__isnull=False, thumb_key__isnull=False),
                name="photo_ready_has_files",
            ),
        ]
        indexes = [
            models.Index(fields=["album", "visibility", "number"]),
            models.Index(fields=["processing_status"]),
        ]

    def __str__(self):
        return f"写真 {self.tag}"

    @property
    def tag(self):
        """画面に出す番号札。全画面でこの形にそろえる。"""
        return f"{self.number:04d}"

    @property
    def error_message(self):
        return self.ERRORS.get(self.error_code, "処理できませんでした") if self.error_code else ""


class DeletionRequest(CreatedModel):
    STATUSES = [("received", "未対応"), ("done", "対応済み"), ("rejected", "却下")]
    TRANSITIONS = {"received": {"done", "rejected"}}

    photo = models.ForeignKey(Photo, models.PROTECT, related_name="deletion_requests", verbose_name="写真")
    contact = models.CharField("連絡先", max_length=254, null=True, blank=True)
    reason = models.TextField("理由", blank=True)
    status = models.CharField("状態", max_length=20, choices=STATUSES, default="received")
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, verbose_name="対応した人"
    )
    handled_at = models.DateTimeField("対応日時", null=True, blank=True)

    class Meta:
        db_table = "deletion_requests"
        verbose_name = verbose_name_plural = "削除依頼"
        ordering = ["-created_at"]
        constraints = [one_of("status", ["received", "done", "rejected"], "deletion_request_status")]
