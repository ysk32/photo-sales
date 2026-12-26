"""写真の検査と、配布用・見本・サムネイルの作成。"""

import hashlib
import logging
import math
import uuid
from datetime import datetime

import pyvips
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from photosales.catalog.models import Photo
from photosales.core import storage
from photosales.core.models import SiteSettings
from photosales.core.transitions import InvalidTransition, move

# 使う形式だけを許可する（R10）
pyvips.operation_block_set("VipsForeignLoad", True)
pyvips.operation_block_set("VipsForeignLoadJpeg", False)

THUMB_EDGE = 600  # UIレビュー7番: 2列・高精細の画面では400pxだと粗い
PREVIEW_EDGE = 1200
MAX_ATTEMPTS = 3


logger = logging.getLogger(__name__)


class Rejected(Exception):
    """やり直しても通らない失敗。codeはPhoto.ERRORSの鍵。"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# AdobeRGB（D65）の光の値からsRGBの光の値への変換
ADOBE_GAMMA = 563 / 256
ADOBE_TO_SRGB = [[1.39836, -0.39836, 0], [0, 1, 0], [0, -0.04293, 1.04293]]


def _is_adobe_without_profile(image):
    """カメラには、AdobeRGBの写真に色の情報を埋め込まず、EXIFの印だけを付ける機種がある。"""
    field = "exif-ifd4-InteroperabilityIndex"
    return image.bands == 3 and image.get_typeof(field) != 0 and image.get(field).startswith("R03")


def _to_srgb(image):
    if image.get_typeof("icc-profile-data"):
        return image.icc_transform("srgb", embedded=True)
    if _is_adobe_without_profile(image):
        light = (image / 255) ** ADOBE_GAMMA
        return light.recomb(ADOBE_TO_SRGB).copy(interpretation="scrgb").colourspace("srgb")
    return image if image.interpretation == "srgb" else image.colourspace("srgb")


def _load(data):
    if len(data) > settings.UPLOAD_MAX_BYTES:
        raise Rejected("too_large")
    if not data.startswith(b"\xff\xd8\xff"):
        raise Rejected("not_jpeg")
    try:
        # 形式の推測に任せず、JPEGとしてだけ読む。ここでは見出しだけで、画素はまだ展開しない
        image = pyvips.Image.jpegload_buffer(data, fail_on="truncated")
        if image.width * image.height > settings.UPLOAD_MAX_PIXELS:
            raise Rejected("too_many_pixels")
        return _to_srgb(image.autorot()).cast("uchar").copy_memory()
    except pyvips.Error as exc:
        raise Rejected("broken") from exc


def _watermark(image, text):
    """斜めの文字を全面に焼き込む。

    1行ごとに半分ずらし、1人だけを切り抜いても文字が残る密度にする。文字は薄めにして、
    自分の子どもかどうかは見分けられるようにする。
    """
    size = max(14, min(image.width, image.height) // 13)
    mark = pyvips.Image.text(escape(text), font=f"sans bold {size}", dpi=72)
    cell = mark.embed(0, 0, mark.width + size, mark.height + size)
    pair = cell.join(cell.wrap(x=cell.width // 2, y=0), "vertical")
    # 回した後も四隅まで埋まるよう、対角線の長さの分を並べてから切り出す
    side = math.ceil(math.hypot(image.width, image.height)) + 8
    tile = pair.replicate(side // pair.width + 1, side // pair.height + 1).crop(0, 0, side, side).rotate(-28)
    tile = tile.crop((tile.width - image.width) // 2, (tile.height - image.height) // 2, image.width, image.height)

    def layer(colour, opacity, shift=0):
        alpha = (tile.wrap(x=shift, y=shift) if shift else tile) * opacity
        base = tile.new_from_image(colour).copy(interpretation="srgb")
        return base.bandjoin(alpha.cast("uchar"))

    # 明るい所でも暗い所でも読めるよう、暗い影と白い文字を重ねる
    shadow = max(1, size // 24)
    out = image.composite2(layer([0, 0, 0], 0.3, shadow), "over").composite2(layer([255, 255, 255], 0.42), "over")
    return out.flatten()


def _jpeg(image, quality):
    """EXIFなどの付帯情報はすべて捨てる。色はsRGBにそろえてあるので、色の情報も要らない。"""
    return image.cast("uchar").jpegsave_buffer(Q=quality, keep="none", optimize_coding=True)


def render(data, watermark_text):
    """(配布用, 見本, サムネイル, 幅, 高さ)。どれにも位置情報は残らない。"""
    image = _load(data)
    marked = [
        _jpeg(_watermark(image.thumbnail_image(edge, height=edge, size="down"), watermark_text), q)
        for edge, q in ((PREVIEW_EDGE, 82), (THUMB_EDGE, 78))
    ]
    return _jpeg(image, 95), marked[0], marked[1], image.width, image.height


def read_taken_at(data):
    """原本のEXIFにある撮影日時。ない時や、カメラの時計が未設定の時はNone。

    時差の記録がないカメラが多いので、その時は日本時間とみなす。
    """
    try:
        image = pyvips.Image.jpegload_buffer(data)
        values = [
            # libvipsは「値 (値, 形式, 個数, 長さ)」の形で返す
            image.get(f"exif-ifd2-{name}").split(" (")[0].strip() if image.get_typeof(f"exif-ifd2-{name}") else ""
            for name in ("DateTimeOriginal", "OffsetTimeOriginal")
        ]
        taken = datetime.strptime(values[0], "%Y:%m:%d %H:%M:%S")
    except (pyvips.Error, ValueError):
        return None
    if taken.year < 1900:
        return None
    try:
        return taken.replace(tzinfo=datetime.strptime(values[1], "%z").tzinfo)
    except ValueError:
        return timezone.make_aware(taken)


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
    original_key, written = photo.original_key, []
    try:
        if not original_key:
            # 署名URLが有効な間に差し替えられないよう、写してから検査する
            target = f"original/{photo.event_id}/{photo.pk}/{uuid.uuid4().hex}.jpg"
            storage.copy(photo.upload_key, target)
            original_key = target
        data = storage.read(original_key)
        if len(data) != photo.byte_size:
            raise Rejected("size_mismatch")
        delivery, preview, thumb, width, height = render(data, SiteSettings.load().watermark_text)
        base = f"derived/{photo.event_id}/{photo.pk}/{uuid.uuid4().hex}"
        keys = {n: f"{base}/{n}.jpg" for n in ("delivery", "preview", "thumb")}
        for name, body in (("delivery", delivery), ("preview", preview), ("thumb", thumb)):
            written.append(keys[name])
            storage.write(keys[name], body)
    except Rejected as exc:
        return _finish(photo, started, "rejected", error_code=exc.code, original_key=original_key)
    except Exception:
        status = "failed" if photo.attempts >= MAX_ATTEMPTS else "queued"
        _finish(photo, started, status, error_code="storage", original_key=original_key)
        _discard(written)
        raise
    return _finish(
        photo, started, "ready", error_code=None, original_key=original_key,
        delivery_key=keys["delivery"], preview_key=keys["preview"], thumb_key=keys["thumb"],
        width=width, height=height, taken_at=read_taken_at(data), sha256=hashlib.sha256(data).digest(), attempts=0,
    )


FILE_KEYS = ("original_key", "delivery_key", "preview_key", "thumb_key")


def _finish(before, started, status, **fields):
    """結果をDBに書く。使わなくなったファイルは消す（原本が迷子になって残るのを防ぐ）。"""
    with transaction.atomic():
        photo = Photo.objects.select_for_update().get(pk=before.pk)
        # 途中で別の処理が始まった・削除された時は、こちらの結果を捨てる
        current = (
            photo.processing_status == "processing"
            and photo.processing_started_at == started
            and photo.visibility != "deleted"
        )
        old = {getattr(photo, k) for k in FILE_KEYS}
        if current:
            move(photo, "processing_status", status, Photo.PROCESSING_TRANSITIONS)
            for name, value in fields.items():
                setattr(photo, name, value)
            photo.save()
        kept = {getattr(photo, k) for k in FILE_KEYS}
        unused = (old | {fields.get(k) for k in FILE_KEYS}) - kept
    _discard(unused)
    return photo


def _discard(keys):
    """後片付け。失敗しても処理の結果は変えない。"""
    try:
        storage.delete(*keys)
    except Exception:
        logger.exception("使わなくなった画像を消せませんでした")


@transaction.atomic
def requeue_photo(photo):
    """失敗した写真と、非公開の処理済みの写真を、もう一度処理する（A05・A06）。"""
    from .tasks import process_photo as job

    photo = Photo.objects.select_for_update().get(pk=photo.pk)
    if photo.visibility != "hidden":
        raise InvalidTransition("再処理できるのは、非公開の写真だけです")
    if move(photo, "processing_status", "queued", Photo.PROCESSING_TRANSITIONS):
        photo.attempts, photo.error_code = 0, None
        photo.save()
        job.defer(photo_id=str(photo.pk))
    return photo
