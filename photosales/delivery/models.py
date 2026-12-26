from django.db import models
from django.db.models import F, Q

from photosales.core.models import CreatedModel
from photosales.ordering.models import OrderItem


class DownloadGrant(CreatedModel):
    order_item = models.OneToOneField(OrderItem, models.PROTECT, related_name="grant", verbose_name="明細")
    expires_at = models.DateTimeField("期限")
    max_count = models.PositiveSmallIntegerField("上限")
    used_count = models.PositiveSmallIntegerField("使った回数", default=0)
    revoked_at = models.DateTimeField("取り消した日時", null=True, blank=True)

    class Meta:
        db_table = "download_grants"
        verbose_name = verbose_name_plural = "ダウンロード権"
        constraints = [
            models.CheckConstraint(
                condition=Q(used_count__gte=0) & Q(used_count__lte=F("max_count")), name="grant_used_count"
            ),
            models.CheckConstraint(condition=Q(max_count__gte=1), name="grant_max_count"),
        ]

    @property
    def remaining(self):
        return self.max_count - self.used_count
