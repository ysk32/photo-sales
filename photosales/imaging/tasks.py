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
