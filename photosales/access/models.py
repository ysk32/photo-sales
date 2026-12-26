from django.db import models

from photosales.catalog.models import Album, Event
from photosales.core.models import CreatedModel, TimestampedModel


class AccessCode(TimestampedModel):
    """コード本体は保存しない。発行した画面でだけ見せる。"""

    event = models.ForeignKey(Event, models.PROTECT, related_name="access_codes", verbose_name="イベント")
    code_hmac = models.BinaryField(unique=True)
    key_version = models.PositiveSmallIntegerField()
    label = models.CharField("用途", max_length=100, blank=True, help_text="「A組共通」など。個人名は入れない。")
    expires_at = models.DateTimeField("期限", null=True, blank=True, help_text="空なら販売終了まで。")
    revoked_at = models.DateTimeField("失効日時", null=True, blank=True)
    replaced_by = models.ForeignKey(
        "self", models.PROTECT, null=True, blank=True, related_name="replaces", verbose_name="再発行の先"
    )
    albums = models.ManyToManyField(Album, through="AccessCodeAlbum", related_name="access_codes")

    class Meta:
        db_table = "access_codes"
        verbose_name = verbose_name_plural = "アクセスコード"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.label or 'コード'}（ID {self.pk}）"


class AccessCodeAlbum(models.Model):
    access_code = models.ForeignKey(AccessCode, models.CASCADE)
    album = models.ForeignKey(Album, models.PROTECT)

    class Meta:
        db_table = "access_code_albums"
        constraints = [models.UniqueConstraint(fields=["access_code", "album"], name="access_code_album_unique")]


class AccessAttempt(CreatedModel):
    ip_hmac = models.BinaryField()
    device_hmac = models.BinaryField()
    succeeded = models.BooleanField()

    class Meta:
        db_table = "access_attempts"
        indexes = [
            models.Index(fields=["ip_hmac", "created_at"]),
            models.Index(fields=["device_hmac", "created_at"]),
            models.Index(fields=["created_at"]),
        ]
