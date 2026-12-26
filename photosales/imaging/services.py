"""写真の検査と、配布用・見本・サムネイルの作成。"""

import hashlib
import uuid

import pyvips
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from photosales.catalog.models import Photo
from photosales.core import storage
from photosales.core.models import SiteSettings
from photosales.core.transitions import move

# 使う形式だけを許可する（R10）
pyvips.operation_block_set("VipsForeignLoad", True)
pyvips.operation_block_set("VipsForeignLoadJpeg", False)

THUMB_EDGE = 600  # UIレビュー7番: 2列・高精細の画面では400pxだと粗い
PREVIEW_EDGE = 1200


class Rejected(Exception):
    """やり直しても通らない失敗。codeはPhoto.ERRORSの鍵。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _load(data):
    if len(data) > settings.UPLOAD_MAX_BYTES:
        raise Rejected("too_large")
    if not data.startswith(b"\xff\xd8\xff"):
        raise Rejected("not_jpeg")
    try:
        image = pyvips.Image.new_from_buffer(data, "", fail_on="truncated")
        if image.width * image.height > settings.UPLOAD_MAX_PIXELS:
            raise Rejected("too_many_pixels")
        image = image.autorot()
        if image.get_typeof("icc-profile-data"):
            image = image.icc_transform("srgb", embedded=True)
        elif image.interpretation != "srgb":
            image = image.colourspace("srgb")
        return image.copy_memory()
    except pyvips.Error as exc:
        raise Rejected("broken") from exc


def _watermark(image, text):
    """斜めの文字を全面に焼き込む。切り抜きでは消えない密度にする。"""
    size = max(14, min(image.width, image.height) // 11)
    mark = pyvips.Image.text(escape(text), font=f"sans bold {size}", dpi=72)
    mark = mark.embed(size, size, mark.width + size * 2, mark.height + size * 2).rotate(-28)
    tile = mark.replicate(image.width // mark.width + 2, image.height // mark.height + 2)
    tile = tile.crop(0, 0, image.width, image.height)

    def layer(colour, opacity, shift=0):
        alpha = (tile.wrap(x=shift, y=shift) if shift else tile) * opacity
        base = tile.new_from_image(colour).copy(interpretation="srgb")
        return base.bandjoin(alpha.cast("uchar"))

    # 明るい所でも暗い所でも読めるよう、暗い影と白い文字を重ねる
    out = image.composite2(layer([0, 0, 0], 0.32, 2), "over").composite2(layer([255, 255, 255], 0.5), "over")
    return out.flatten()


def _jpeg(image, quality):
    """EXIFは付けない。色の情報（sRGB）だけを残す。"""
    return image.cast("uchar").jpegsave_buffer(Q=quality, keep="none", optimize_coding=True)


def render(data, watermark_text):
    """(配布用, 見本, サムネイル, 幅, 高さ)。どれにも位置情報は残らない。"""
    image = _load(data)
    marked = [
        _jpeg(_watermark(image.thumbnail_image(edge, height=edge, size="down"), watermark_text), q)
        for edge, q in ((PREVIEW_EDGE, 82), (THUMB_EDGE, 78))
    ]
    return _jpeg(image, 95), marked[0], marked[1], image.width, image.height


def process_photo(photo_id):
    """1枚を処理する。二重に動いても壊れないよう、出力先は毎回変え、最後にDBをまとめて切り替える。"""
    with transaction.atomic():
        photo = Photo.objects.select_for_update().get(pk=photo_id)
        if photo.processing_status != "queued" or photo.visibility == "deleted":
            return photo
        move(photo, "processing_status", "processing", Photo.PROCESSING_TRANSITIONS)
        photo.processing_started_at = started = timezone.now()
        photo.attempts += 1
        photo.save()
    try:
        original_key = photo.original_key
        if not original_key:
            # 署名URLが有効な間に差し替えられないよう、写してから検査する
            original_key = f"original/{photo.event_id}/{photo.pk}/{uuid.uuid4().hex}.jpg"
            storage.copy(photo.upload_key, original_key)
        data = storage.read(original_key)
        delivery, preview, thumb, width, height = render(data, SiteSettings.load().watermark_text)
        base = f"derived/{photo.event_id}/{photo.pk}/{uuid.uuid4().hex}"
        keys = {n: f"{base}/{n}.jpg" for n in ("delivery", "preview", "thumb")}
        for name, body in (("delivery", delivery), ("preview", preview), ("thumb", thumb)):
            storage.write(keys[name], body)
    except Rejected as exc:
        return _finish(photo_id, started, "rejected", error_code=exc.code)
    except Exception:
        _finish(photo_id, started, "failed" if photo.attempts >= 3 else "queued", error_code="storage")
        raise
    return _finish(
        photo_id, started, "ready", error_code=None, original_key=original_key,
        delivery_key=keys["delivery"], preview_key=keys["preview"], thumb_key=keys["thumb"],
        width=width, height=height, sha256=hashlib.sha256(data).digest(), attempts=0,
    )


def _finish(photo_id, started, status, **fields):
    with transaction.atomic():
        photo = Photo.objects.select_for_update().get(pk=photo_id)
        # 途中で別の処理が始まった・削除された時は、こちらの結果を捨てる
        if photo.processing_status != "processing" or photo.processing_started_at != started:
            return photo
        move(photo, "processing_status", status, Photo.PROCESSING_TRANSITIONS)
        for name, value in fields.items():
            setattr(photo, name, value)
        photo.save()
        return photo
