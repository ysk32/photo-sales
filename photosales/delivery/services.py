"""ダウンロード権。"""

from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from photosales.core.models import SiteSettings

from .models import DownloadGrant

# 表示の理由。文面はテンプレートで決める
OK, STOPPED, PHOTO_DELETED, EXPIRED, USED_UP, NOT_READY = (
    "ok", "stopped", "photo_deleted", "expired", "used_up", "not_ready"
)


def create_grants(order, now):
    """明細ごとにDL権を作る。写真が削除済みなら取り消し済みで作り、Trueを返す。"""
    site = SiteSettings.load()
    any_deleted = False
    for item in order.items.select_related("photo"):
        deleted = item.photo.visibility == "deleted"
        any_deleted |= deleted
        DownloadGrant.objects.create(
            order_item=item,
            # 最終確認で見せた条件を守る。設定が後で変わっても、この注文には影響しない
            expires_at=now + timedelta(days=order.confirmation.get("download_days", site.download_days)),
            max_count=order.confirmation.get("download_max_count", site.download_max_count),
            revoked_at=now if deleted else None,
        )
    return any_deleted


def grant_state(item, now=None):
    """この明細を今ダウンロードできるか。できない時は理由を返す。"""
    now = now or timezone.now()
    order, grant = item.order, getattr(item, "grant", None)
    if item.photo.visibility == "deleted":
        # 期限が過ぎた後に消しただけなら、購入者には期限切れと伝える（保存期限の自動削除など）
        gone_at = item.photo.deleted_at or now
        return EXPIRED if grant and grant.expires_at <= gone_at else PHOTO_DELETED
    if grant is None:
        return NOT_READY
    if order.payment_status != "paid" or order.fulfillment_status != "fulfilled" or grant.revoked_at:
        return STOPPED
    if grant.expires_at <= now:
        return EXPIRED
    if grant.used_count >= grant.max_count:
        return USED_UP
    return OK


def claim_download(item):
    """回数を1増やせた時だけTrue。条件つきの1つのUPDATEなので、同時に押されても上限を超えない。"""
    return bool(
        DownloadGrant.objects.filter(
            order_item=item, revoked_at=None, expires_at__gt=timezone.now(), used_count__lt=F("max_count"),
            order_item__order__payment_status="paid", order_item__order__fulfillment_status="fulfilled",
        ).exclude(order_item__photo__visibility="deleted").update(used_count=F("used_count") + 1)
    )
