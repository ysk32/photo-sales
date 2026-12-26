"""要対応の一覧（A02）。"""

from django.conf import settings
from django.db.models import Count, Sum
from procrastinate.contrib.django.models import ProcrastinateJob

from photosales.catalog.models import DeletionRequest, Event, Photo
from photosales.core.models import SiteSettings, StorageUsage
from photosales.ordering.models import EmailMessage, Order
from photosales.ordering.services import NOT_SENT
from photosales.payment.models import WebhookEvent

from .admin_catalog import EVENT_CHECKS
from .operations import link

# それぞれの一覧で失敗を見せるので、ジョブとしては数えない
SHOWN_ELSEWHERE = ["send_email", "process_webhook", "process_photo"]


def tasks():
    """(文, 件数, 一覧のURL)。0件のものは出さない。"""
    reasons = dict(
        Order.objects.exclude(attention_reason=None).order_by().values_list("attention_reason").annotate(Count("pk"))
    )
    photos = Photo.objects.exclude(visibility="deleted")
    rows = [
        *((f"注文: {text}", reasons.get(key, 0), link("admin:ordering_order_changelist", attention=key))
          for key, text in Order.ATTENTION),
        *((text, find(Event.objects.all()).count(), link("admin:catalog_event_changelist", check=key))
          for key, (text, find) in EVENT_CHECKS.items()),
        ("写真の削除・非公開の依頼", DeletionRequest.objects.filter(status="received").count(),
         link("admin:catalog_deletionrequest_changelist", status__exact="received")),
        ("処理に失敗した写真", photos.filter(processing_status="failed").count(),
         link("admin:catalog_photo_changelist", processing_status__exact="failed")),
        ("使えない形式の写真", photos.filter(processing_status="rejected").count(),
         link("admin:catalog_photo_changelist", processing_status__exact="rejected")),
        ("送れなかったメール", EmailMessage.objects.filter(status="failed").exclude(
            last_error__startswith=NOT_SENT).count(),
         link("admin:ordering_emailmessage_changelist", status="failed")),
        ("処理に失敗したStripeからの通知", WebhookEvent.objects.filter(status="failed").count(),
         link("admin:payment_webhookevent_changelist", status__exact="failed")),
        ("失敗したそのほかの処理",
         ProcrastinateJob.objects.filter(status="failed").exclude(task_name__in=SHOWN_ELSEWHERE).count(),
         link("admin:procrastinate_procrastinatejob_changelist", status="failed")),
    ]
    found = [{"text": text, "count": count, "unit": "件", "url": url} for text, count, url in rows if count]
    usage = StorageUsage.objects.first()
    if usage and usage.current_level:
        found.insert(0, {
            "text": "保存先の容量の上限に近づいています。上限を増やすか、終わったイベントの保存期限を早めてください",
            "count": usage.percent, "unit": "%", "url": link("admin:catalog_event_changelist"),
        })
    return found


def context():
    kept = Photo.objects.filter(files_purged_at=None).exclude(processing_status="uploading")
    total = kept.aggregate(bytes=Sum("byte_size"), count=Count("pk"))
    return {
        "tasks": tasks(),
        "missing": SiteSettings.load().missing_fields(),
        "usage": StorageUsage.objects.first(), "storage_limit": settings.STORAGE_LIMIT_BYTES,
        "photo_bytes": total["bytes"] or 0, "photo_count": total["count"],
        "shortcuts": [
            (text, url) for text, url in [
                ("イベントを作る", link("admin:catalog_event_add")), ("写真を送る", link("backoffice_upload")),
                ("コードを発行する", link("code_issue")),
            ] if url
        ],
    }
