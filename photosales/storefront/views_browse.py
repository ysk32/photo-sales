"""購入者の「見る・選ぶ」画面（B01〜B05）と公開ページ（L01〜L04）。"""

import re
import secrets
import unicodedata
from datetime import timedelta
from functools import wraps

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count
from django.http import Http404, HttpResponse, HttpResponseNotFound, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from photosales import workflows
from photosales.access import services as access
from photosales.access.models import AccessCode
from photosales.catalog.models import DeletionRequest
from photosales.core import storage
from photosales.core.models import SiteSettings
from photosales.core.net import rate_limit_ip
from photosales.ordering import cart as carts
from photosales.ordering.links import purchased_photo_ids

from .orders import openable_orders

PAGE_SIZE = 60
DEVICE_COOKIE = "device"
REQUESTS_KEY = "deletion_requests"  # この端末で依頼した写真 {写真ID: 連絡先を書いたか}
REQUEST_LIMIT, REQUEST_WINDOW = 3, timedelta(hours=24)  # 同じコードから同じ写真への、未対応の依頼の上限
MEDIA_KEYS = {"thumb": "thumb_key", "preview": "preview_key"}

private = cache_control(private=True, no_store=True)


def _some_codes_died(request):
    """持っているコードの中に、使えなくなったものがあるか。"""
    return len(request.session.get(access.SESSION_KEY, [])) > len(access.get_scope(request).codes)


def needs_code(view):
    """有効なコードがなければB01へ戻す。理由はB01が示す。

    コードの一部だけが使えなくなった時も、見つからない写真やアルバムからはB01へ戻す。
    範囲外の写真があるかどうかを知らせないよう、404になるものはすべて同じに扱う。
    """

    @wraps(view)
    def inner(request, **kwargs):
        if access.get_scope(request):
            try:
                return view(request, **kwargs)
            except Http404:
                if not _some_codes_died(request):
                    raise
        url = reverse("code_entry", query={"need": "code"})
        if request.headers.get("HX-Request"):
            return HttpResponse(headers={"HX-Redirect": url})
        return redirect(url)

    return private(inner)


# --- B01 コード入力 ---

@require_http_methods(["GET", "HEAD", "POST"])
@private
def code_entry(request):
    device = request.COOKIES.get(DEVICE_COOKIE) or secrets.token_urlsafe(24)
    response = _enter_code(request, device) if request.method == "POST" else _code_page(request)
    if DEVICE_COOKIE not in request.COOKIES:
        response.set_cookie(
            DEVICE_COOKIE, device, max_age=60 * 60 * 24 * 365, httponly=True, samesite="Lax",
            secure=settings.SESSION_COOKIE_SECURE,
        )
    return response


def _enter_code(request, device):
    raw = request.POST.get("code", "")[:100]
    if not access.normalize(raw):
        return _code_page(request, error="empty")
    ip = rate_limit_ip(request)
    wait = access.attempt_wait_seconds(ip, device)
    if wait:
        response = _code_page(request, raw=raw, wait=wait, status=429)
        response["Retry-After"] = str(wait)
        return response
    code, closed_event = access.find_code(raw)
    access.record_attempt(ip, device, bool(code or closed_event))
    if closed_event:
        return render(request, "storefront/sale_closed.html", {
            "event": closed_event, "ended_on_schedule": closed_event.sales_end_at <= timezone.now(),
            "orders": openable_orders(request),
        })
    if code is None:
        return _code_page(request, raw=raw, error="wrong")
    request.session.cycle_key()  # ログイン固定を避ける
    access.add_code(request, code)
    access.forget_dead_codes(request)
    return redirect(_event_url(request, code.event))


def _event_url(request, event):
    """アルバムが1つだけなら、アルバム一覧を飛ばす。"""
    albums = list(access.get_scope(request).albums(event)[:2])
    if len(albums) == 1:
        return reverse("photo_list", args=[albums[0].pk])
    return reverse("album_list", args=[event.pk])


def _code_page(request, *, raw="", error=None, wait=0, status=200):
    scope = access.get_scope(request)
    died = _some_codes_died(request)
    if died:
        access.forget_dead_codes(request)
    resume = [
        {"event": e, "url": _event_url(request, e), "count": carts.load(request, e).count} for e in scope.events
    ]
    return render(request, "storefront/code_entry.html", {
        "raw": raw, "error": error, "wait": wait, "resume": resume,
        "lost": died and not scope, "partly_lost": died and bool(scope), "orders": openable_orders(request),
        "need": not scope and request.GET.get("need") == "code",
    }, status=status)


# --- B02 アルバム一覧 ---

@require_safe
@needs_code
def album_list(request, event_id):
    scope = access.get_scope(request)
    event = get_object_or_404(scope.events, pk=event_id)
    photos = scope.photos().filter(event=event)
    counts = dict(photos.order_by().values_list("album").annotate(n=Count("pk")))
    covers = {p.album_id: p for p in photos.order_by("album_id", "number").distinct("album_id")}
    albums = [
        {"album": a, "count": counts.get(a.pk, 0), "cover": covers.get(a.pk)} for a in scope.albums(event)
    ]
    return render(request, "storefront/album_list.html", {
        "event": event, "albums": albums, "cart": carts.load(request, event),
    })


# --- B03 写真一覧 ---

def _list_url(photos, photo):
    """一覧の中の、その写真の位置。photosは見てよい写真。"""
    before = photos.filter(album=photo.album_id, number__lt=photo.number).count()
    page = before // PAGE_SIZE + 1
    url = reverse("photo_list", args=[photo.album_id], query={"page": page} if page > 1 else None)
    return f"{url}#photo-{photo.tag}"


def _photo_number(raw):
    """全角や「No.」が付いていても、写真番号として読む。読めなければNone。"""
    digits = re.sub(r"\D", "", unicodedata.normalize("NFKC", raw))
    return int(digits) if digits and len(digits) <= 9 else None


@require_safe
@needs_code
def photo_list(request, album_id):
    scope = access.get_scope(request)
    album = get_object_or_404(scope.albums(), pk=album_id)
    event, photos = album.event, scope.photos()
    searched = request.GET.get("number", "").strip()[:20]
    if searched:
        number = _photo_number(searched)
        found = photos.filter(event=event, number=number).first() if number is not None else None
        if found:
            return redirect(_list_url(photos, found))
    page = Paginator(photos.filter(album=album).order_by("number"), PAGE_SIZE).get_page(request.GET.get("page"))
    selected, purchased = carts.selected_ids(request, event), purchased_photo_ids(request, event)
    for photo in page:
        photo.is_selected = str(photo.pk) in selected
        photo.is_purchased = str(photo.pk) in purchased
    next_count = min(PAGE_SIZE, page.paginator.count - page.end_index())
    return render(request, "storefront/photo_list.html", {
        "event": event, "album": album, "albums": scope.albums(event), "page": page, "next_count": next_count,
        "searched": searched, "page_size": PAGE_SIZE, "cart": carts.load(request, event),
    })


# --- B04 写真の拡大 ---

def _get_photo(request, photo_id):
    """見てよい写真。範囲外・非公開・削除済みは区別せず404。"""
    return get_object_or_404(access.get_scope(request).photos().select_related("album", "event"), pk=photo_id)


@require_safe
@needs_code
def photo_detail(request, photo_id):
    photo = _get_photo(request, photo_id)
    photos = access.get_scope(request).photos()
    siblings = photos.filter(album=photo.album_id)
    before = siblings.filter(number__lt=photo.number)
    photo.is_selected = str(photo.pk) in carts.selected_ids(request, photo.event)
    orders = openable_orders(request, photo=photo, limit=1)
    return render(request, "storefront/photo_detail.html", {
        "photo": photo, "event": photo.event, "position": before.count() + 1, "total": siblings.count(),
        "previous": before.order_by("-number").first(),
        "next": siblings.filter(number__gt=photo.number).order_by("number").first(),
        "list_url": _list_url(photos, photo), "cart": carts.load(request, photo.event),
        "is_purchased": str(photo.pk) in purchased_photo_ids(request, photo.event),
        "order": orders[0] if orders else None,
    })


@require_POST
@needs_code
def toggle_photo(request, photo_id):
    """選ぶ・外す。戻り先は送られた値を使わず、サーバーで決める。"""
    photo = _get_photo(request, photo_id)
    selected = str(photo.pk) in carts.selected_ids(request, photo.event)
    # 続けて押しても行き過ぎないよう、画面が求めた状態（1か0）に合わせる
    wanted = {"1": True, "0": False}.get(request.POST.get("on"), not selected)
    if wanted:
        carts.add(request, photo)
    else:
        carts.remove(request, photo)
    in_detail = request.POST.get("view") == "detail"
    if request.headers.get("HX-Request"):
        photo.is_selected = wanted
        return render(request, "storefront/_toggled.html", {
            "photo": photo, "event": photo.event, "in_detail": in_detail, "cart": carts.load(request, photo.event),
        })
    if in_detail:
        return redirect("photo_detail", photo_id=photo.pk)
    return redirect(_list_url(access.get_scope(request).photos(), photo))


# --- B05 削除・非公開の依頼 ---

class DeletionRequestForm(forms.Form):
    reason = forms.CharField(required=False, max_length=1000)
    contact = forms.CharField(required=False, max_length=254)


@require_http_methods(["GET", "HEAD", "POST"])
@needs_code
def deletion_request(request, photo_id):
    photo = _get_photo(request, photo_id)
    sent = request.session.get(REQUESTS_KEY, {})
    form = DeletionRequestForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if str(photo.pk) in sent:
            return redirect("deletion_request", photo_id=photo.pk)
        if form.is_valid():
            if not _receive_request(access.get_scope(request).code_for(photo), photo, **form.cleaned_data):
                return _request_page(request, photo, form, limited=True)
            request.session[REQUESTS_KEY] = {**sent, str(photo.pk): bool(form.cleaned_data["contact"])}
            return redirect("deletion_request", photo_id=photo.pk)
    return _request_page(request, photo, form)


def _request_page(request, photo, form, *, limited=False):
    sent = request.session.get(REQUESTS_KEY, {})
    return render(request, "storefront/deletion_request.html", {
        "photo": photo, "event": photo.event, "form": form, "limited": limited,
        "sent": str(photo.pk) in sent, "has_contact": sent.get(str(photo.pk)),
        "list_url": _list_url(access.get_scope(request).photos(), photo),
    }, status=429 if limited else 200)


@transaction.atomic
def _receive_request(code, photo, *, reason, contact):
    """依頼を受け付ける。同じコードから同じ写真への未対応の依頼が多すぎる時だけ、受け付けずFalseを返す。

    Cookieを捨てても効くよう、どのコードから来た依頼かをキャッシュに控える。写真ごとに控えると
    件数が増えてキャッシュからほかの制限を追い出すため、コードごとに1つにまとめる。
    """
    # 同じコードからの依頼を1件ずつ進める。注文がコードを参照する時のロックとはぶつからない
    AccessCode.objects.select_for_update(no_key=True).get(pk=code.pk)
    key = f"deletion-requests:{code.pk}"
    now = timezone.now()
    recent = DeletionRequest.objects.filter(pk__in=cache.get(key, []), created_at__gt=now - REQUEST_WINDOW)
    waiting = recent.filter(photo=photo, status="received")
    if waiting.count() >= REQUEST_LIMIT:
        # 二重に押した2回目は、すでに受け付けた依頼と同じ扱いにする
        return waiting.filter(reason=reason, contact=contact or None).exists()
    row = workflows.receive_deletion_request(photo, reason=reason, contact=contact or None)
    cache.set(key, list({*recent.values_list("pk", flat=True), row.pk}), REQUEST_WINDOW.total_seconds())
    return True


# --- 画像 ---

@require_safe
@private
def photo_media(request, photo_id, size):
    """権限を毎回確かめ、短時間だけ使えるURLへ転送する。"""
    if size not in MEDIA_KEYS:
        raise Http404
    photo = get_object_or_404(access.get_scope(request).photos(), pk=photo_id)
    return HttpResponseRedirect(storage.signed_get_url(getattr(photo, MEDIA_KEYS[size])))


# --- 公開ページとその他 ---

PUBLIC_PAGES = {
    "about": "サービスの案内", "tokushoho": "特定商取引法に基づく表記",
    "privacy": "プライバシーポリシー", "terms": "利用規約",
}


@require_safe
def public_page(request, page):
    text = getattr(SiteSettings.load(), f"{page}_text")
    return render(request, "storefront/public_page.html", {"page": page, "title": PUBLIC_PAGES[page], "text": text})


def theme_css(request):
    """運営者が選んだ基本の色。CSPでstyle属性を使えないため、CSSとして配る。"""
    response = HttpResponse(f":root{{--brand:{SiteSettings.load().brand_color}}}", content_type="text/css")
    response["Cache-Control"] = "public, max-age=300"
    return response


def not_found(request, exception=None):
    return HttpResponseNotFound(render_to_string("404.html", request=request))
