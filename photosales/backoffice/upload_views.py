"""A05 一括アップロード。写真はブラウザから保存先へ直接送り、ここは行の作成と確認だけをする。"""

import json
import re
import uuid
from collections import Counter
from functools import wraps

from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Max
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST

from photosales import workflows
from photosales.catalog.models import Album, DeletionRequest, Event, Photo
from photosales.core import audit, storage
from photosales.core.models import AuditLog
from photosales.core.transitions import InvalidTransition, move
from photosales.imaging.services import requeue_photo
from photosales.imaging.tasks import process_photo

from .access import operator_required
from .operations import selling_step

START_LIMIT = 100  # 1回のAPIで受ける枚数。クライアントが分割して送る
REVIEW_LIMIT = 300  # 確認の一覧に1度に出す枚数
FAILURE_LIMIT = 100
OPEN_STATUSES = ["draft", "published", "closed"]


class BadRequest(Exception):
    pass


def _albums():
    """写真を足せるアルバム。写真を消し始めたイベントは除く。"""
    return Album.objects.filter(event__status__in=OPEN_STATUSES).select_related("event")


def _uuids(values):
    try:
        return [uuid.UUID(str(v)) for v in values]
    except (ValueError, TypeError) as exc:
        raise BadRequest("指定が正しくありません") from exc


def _find_album(value):
    try:
        return _albums().filter(pk=uuid.UUID(str(value))).first()
    except ValueError:
        return None


def _album_or_404(value):
    album = _find_album(value)
    if album is None:
        raise Http404
    return album


def _json_api(view):
    """JSONを受けるAPI。形が違う時は400を返す。"""

    @wraps(view)
    def wrapper(request):
        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise BadRequest("指定が正しくありません")
            return JsonResponse(view(request, body))
        except ValueError:
            return JsonResponse({"error": "指定が正しくありません"}, status=400)
        except BadRequest as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    return operator_required(require_POST(wrapper))


def natural_key(name):
    """DSC_2 を DSC_10 より前にする。"""
    return [(0, int(p), "") if p.isdecimal() else (1, 0, p) for p in re.split(r"(\d+)", name.lower()) if p]


# --- 画面 ---

def _counts(album):
    rows = album.photos.exclude(visibility="deleted").values("processing_status", "visibility")
    counts = Counter()
    for row in rows.annotate(n=Count("pk")).order_by():
        counts[row["processing_status"]] += row["n"]
        if row["processing_status"] == "ready":
            counts[row["visibility"]] += row["n"]
    return {k: counts[k] for k in ("uploading", "queued", "processing", "ready", "rejected", "failed", "hidden", "visible")}


def _review(album, after):
    """公開前の写真。重複・削除依頼・いったん非公開にした写真は、最初は選ばない。"""
    photos = list(album.photos.filter(processing_status="ready", visibility="hidden", number__gt=after)[:REVIEW_LIMIT])
    first = {}
    same = album.event.photos.exclude(visibility="deleted").filter(sha256__in=[p.sha256 for p in photos if p.sha256])
    for other in same.select_related("album").order_by("number"):
        first.setdefault(bytes(other.sha256), other)
    ids = [p.pk for p in photos]
    requested = set(DeletionRequest.objects.filter(photo__in=ids).values_list("photo_id", flat=True))
    hidden_before = set(
        AuditLog.objects.filter(target_type="photo", target_id__in=[str(i) for i in ids], action="photo_hidden")
        .values_list("target_id", flat=True)
    )
    for p in photos:
        other = first.get(bytes(p.sha256)) if p.sha256 else None
        if p.pk in requested:
            p.caution = "削除・非公開の依頼あり"
        elif other and other.pk != p.pk:
            place = "" if other.album_id == p.album_id else f"（{other.album.name}）"
            p.caution = f"{other.tag}{place}と同じ写真"
        elif str(p.pk) in hidden_before:
            p.caution = "運営者が非公開にした写真"
        else:
            p.caution = ""
    return photos


@operator_required
@require_GET
def upload(request):
    asked = request.GET.get("album")
    album = _find_album(asked) if asked else None
    context = {
        **admin.site.each_context(request), "title": "写真のアップロード", "album": album,
        "albums": _albums().order_by("-event__created_at", "event_id", "sort_order", "id"),
        "no_albums": Event.objects.filter(status__in=OPEN_STATUSES, albums=None).order_by("-created_at"),
        "not_found": bool(asked) and album is None,
        "max_mb": settings.UPLOAD_MAX_BYTES // (1024 * 1024), "max_bytes": settings.UPLOAD_MAX_BYTES,
        "start_limit": START_LIMIT,
    }
    if album:
        counts = _counts(album)
        after = request.GET.get("after", "")
        after = int(after) if after.isascii() and after.isdigit() and len(after) < 10 else 0
        review = _review(album, after)
        last = review[-1].number if review else after
        more = album.photos.filter(processing_status="ready", visibility="hidden", number__gt=last).exists()
        failures = album.photos.filter(processing_status__in=["failed", "rejected"]).exclude(visibility="deleted")
        context |= {
            "next_step": selling_step(album.event), "counts": counts, "waiting": counts["queued"] + counts["processing"], "review": review,
            "after": after, "next_after": last if more else None, "cautions": sum(bool(p.caution) for p in review),
            "failures": failures[:FAILURE_LIMIT], "failure_count": counts["failed"] + counts["rejected"],
        }
    return render(request, "backoffice/upload.html", context)


def _back(album):
    return redirect(f"{reverse('backoffice_upload')}?album={album.pk}#result")


@operator_required
@require_POST
def publish(request):
    """選んだ処理済みの写真をまとめて公開する。"""
    album = _album_or_404(request.POST.get("album"))
    try:
        ids = _uuids(request.POST.getlist("photo")[:REVIEW_LIMIT])
    except BadRequest as exc:
        raise Http404 from exc
    numbers = []
    with transaction.atomic():
        rows = album.photos.filter(pk__in=ids, processing_status="ready", visibility="hidden")
        for photo in rows.order_by("pk"):
            try:
                workflows.set_visibility(photo, True)
            except InvalidTransition:  # 同時に削除・再処理された
                continue
            numbers.append(photo.number)
        if numbers:
            audit.record(
                "photos_published", album, request=request, actor="operator",
                detail={"count": len(numbers), "numbers": sorted(numbers)},
            )
    if numbers:
        messages.success(request, format_html("{}枚を公開しました。{}", len(numbers), selling_step(album.event)))
    else:
        messages.warning(request, "公開する写真を選んでください。")
    return _back(album)


@operator_required
@require_POST
def requeue(request):
    """処理に失敗した写真を、もう一度処理する。送り直しはいらない。"""
    album = _album_or_404(request.POST.get("album"))
    count = 0
    with transaction.atomic():
        for photo in album.photos.filter(processing_status="failed", visibility="hidden").order_by("pk"):
            requeue_photo(photo)
            count += 1
        if count:
            audit.record("photos_requeued", album, request=request, actor="operator", detail={"count": count})
    messages.success(request, f"{count}枚の処理をやり直します。")
    return _back(album)


@operator_required
@require_GET
def photo_image(request, photo_id, kind):
    """運営者の確認用。公開前の写真も見られる。購入者の画面からは使わない。"""
    if kind not in ("thumb", "preview"):
        raise Http404
    photo = get_object_or_404(Photo.objects.exclude(visibility="deleted"), pk=photo_id)
    key = getattr(photo, f"{kind}_key")
    if not key:
        raise Http404
    return redirect(storage.signed_get_url(key))


# --- 送信のAPI ---

def _read_files(files):
    if not isinstance(files, list) or not files:
        raise BadRequest("写真がありません")
    if len(files) > START_LIMIT:
        raise BadRequest(f"1回に送れるのは{START_LIMIT}枚までです")
    rows = []
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("name"), str) or type(f.get("size")) is not int:
            raise BadRequest("指定が正しくありません")
        # PostgreSQLはNULを保存できない
        name = f["name"].replace("\x00", "")
        if not 1 <= f["size"] <= settings.UPLOAD_MAX_BYTES:
            raise BadRequest(f"{name[:80]}: 大きさが対象外です")
        rows.append((name[-255:], f["size"], f.get("photo")))
    return rows


@_json_api
def api_start(request, body):
    """写真の行を作り、送り先のURLを返す。結果は受け取った順。

    送信が終わっていない行は使い回す。行のIDがあればその行を、なければ（画面を開き直した時）
    名前と大きさが同じ行を使う。`using` は、同じ画面で別のファイルが使っている行。
    """
    files = _read_files(body.get("files"))
    using = _uuids(body.get("using") or [])
    album = _find_album(body.get("album"))
    if album is None:
        raise BadRequest("アルバムが見つかりません")
    with transaction.atomic():
        # 同時に送っても番号が重ならないよう、イベントの行で順番を付ける
        event = Event.objects.select_for_update().get(pk=album.event_id)
        if event.status not in OPEN_STATUSES:
            raise BadRequest("このイベントには写真を追加できません")
        # 送信完了と重ならないよう、使い回す行もロックする
        unsent = {
            p.pk: p for p in album.photos.select_for_update().filter(
                processing_status="uploading", visibility="hidden", original_filename__in=[n for n, _, _ in files]
            ).order_by("pk")
        }
        known = {_uuids([f[2]])[0] for f in files if f[2]}
        blocked = known | set(using)
        number = event.photos.aggregate(last=Max("number"))["last"] or 0
        created, result = [], [None] * len(files)
        for i in sorted(range(len(files)), key=lambda i: natural_key(files[i][0])):
            name, size, photo_id = files[i]
            if photo_id:
                photo = unsent.pop(_uuids([photo_id])[0], None)
                finished = album.photos.filter(pk=photo_id).exclude(processing_status="uploading")
                if photo is None and finished.exists():
                    # すでに送信が終わっている（完了の返事だけが届かなかった）
                    result[i] = {"photo": photo_id, "done": True}
                    continue
            else:
                match = (p for p in unsent.values() if p.pk not in blocked)
                photo = next((p for p in match if (p.original_filename, p.byte_size) == (name, size)), None)
                if photo:
                    del unsent[photo.pk]
            if photo is None:
                number += 1
                photo = Photo(album=album, event=event, number=number, original_filename=name, byte_size=size)
                photo.upload_key = f"upload/{event.pk}/{photo.pk}"
                created.append(photo)
            elif photo.byte_size != size:
                photo.byte_size = size
                photo.save(update_fields=["byte_size", "updated_at"])
            result[i] = {
                "photo": str(photo.pk), "tag": photo.tag,
                "url": storage.signed_put_url(photo.upload_key, size=size, content_type="image/jpeg"),
            }
        Photo.objects.bulk_create(created)
        if created:
            audit.record(
                "photos_upload_started", album, request=request, actor="operator",
                detail={"count": len(created), "first": created[0].number, "last": created[-1].number},
            )
    return {"files": result}


@_json_api
def api_complete(request, body):
    """届いた大きさを確かめ、画像処理に回す。何度呼んでも処理は1回だけ登録する。"""
    pk = _uuids([body.get("photo")])[0]
    photo = Photo.objects.filter(pk=pk, album__in=_albums()).first()
    if photo is None:
        raise BadRequest("写真が見つかりません")
    if photo.processing_status != "uploading":
        return {"ok": True}
    actual = storage.size(photo.upload_key)
    with transaction.atomic():
        photo = Photo.objects.select_for_update().get(pk=pk)
        if photo.processing_status != "uploading":
            return {"ok": True}
        if photo.visibility == "deleted":
            raise BadRequest("この写真は削除されています")
        if actual != photo.byte_size:
            # 送信中のままにして、同じ番号で送り直せるようにする
            photo.error_code = "size_mismatch"
            photo.save(update_fields=["error_code", "updated_at"])
            return {"ok": False, "error": photo.error_message}
        move(photo, "processing_status", "queued", Photo.PROCESSING_TRANSITIONS)
        photo.error_code = None
        photo.save()
        process_photo.defer(photo_id=str(photo.pk))
    return {"ok": True}


@operator_required
@require_GET
def api_status(request):
    """アルバムの処理の状態をまとめて返す。画面が間隔を空けて見に来る。"""
    return JsonResponse(_counts(_album_or_404(request.GET.get("album"))))
