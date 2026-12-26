from datetime import timedelta

from django.utils import timezone
from procrastinate import RetryStrategy
from procrastinate.contrib.django import app

from photosales.catalog.models import Photo
from photosales.core import storage


@app.task(name="process_photo", retry=RetryStrategy(max_attempts=3, wait=20))
def process_photo(photo_id):
    from .services import process_photo as run

    run(photo_id)


@app.task(name="purge_photo_files", retry=RetryStrategy(max_attempts=10, exponential_wait=5))
def purge_photo_files(photo_id):
    """削除した写真のファイルを、原本も含めて消す。"""
    photo = Photo.objects.get(pk=photo_id)
    if photo.visibility != "deleted":
        return
    storage.delete(photo.upload_key, photo.original_key, photo.delivery_key, photo.preview_key, photo.thumb_key)
    Photo.objects.filter(pk=photo.pk).update(
        files_purged_at=timezone.now(), upload_key=None, original_key=None, delivery_key=None,
        preview_key=None, thumb_key=None,
    )


@app.periodic(cron="*/10 * * * *")
@app.task(name="requeue_stuck_photos", queueing_lock="requeue_stuck_photos")
def requeue_stuck_photos(timestamp=None):
    """処理中のまま15分たった写真を、処理待ちに戻す（ワーカーが途中で落ちた時）。"""
    from .services import MAX_ATTEMPTS

    limit = timezone.now() - timedelta(minutes=15)
    for photo in Photo.objects.filter(processing_status="processing", processing_started_at__lt=limit):
        # 処理のたびにワーカーを落とす写真を、いつまでも繰り返さない
        again = photo.attempts < MAX_ATTEMPTS
        values = {"processing_status": "queued"} if again else {"processing_status": "failed", "error_code": "stopped"}
        changed = Photo.objects.filter(
            pk=photo.pk, processing_status="processing", processing_started_at=photo.processing_started_at
        ).update(**values)
        if changed and again:
            process_photo.defer(photo_id=str(photo.pk))


@app.periodic(cron="5 * * * *")
@app.task(name="discard_unsent_photos", queueing_lock="discard_unsent_photos")
def discard_unsent_photos(timestamp=None):
    """24時間届かなかったアップロードを、行ごと消す。"""
    limit = timezone.now() - timedelta(hours=24)
    for photo in Photo.objects.filter(processing_status="uploading", created_at__lt=limit):
        storage.delete(photo.upload_key)
        Photo.objects.filter(pk=photo.pk, processing_status="uploading").delete()


@app.periodic(cron="1 * * * *")
@app.task(name="close_ended_events", queueing_lock="close_ended_events")
def close_ended_events(timestamp=None):
    """販売終了を過ぎたイベントを closed にする。閲覧と購入は、これを待たずに時刻で止まる。"""
    from photosales import workflows
    from photosales.catalog.models import Event

    for event in Event.objects.filter(status="published", sales_end_at__lte=timezone.now()):
        workflows.change_event_status(event, "closed")
