"""購入者の「買う・受け取る」画面（B06〜B10）。業務の規則は workflows / ordering / delivery にある。"""

import logging
import re
import secrets
import time
import unicodedata
from collections import defaultdict
from datetime import timedelta
from functools import wraps

import stripe
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Sum
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from photosales import workflows
from photosales.access.services import get_scope
from photosales.catalog.models import Photo
from photosales.core import audit, storage
from photosales.delivery import services as delivery
from photosales.ordering import cart as carts
from photosales.ordering import links
from photosales.ordering.cart import tax_included
from photosales.ordering.models import Order
from photosales.ordering.services import mask_email
from photosales.payment.gateway import get_gateway

from .orders import find_order, openable_orders

logger = logging.getLogger(__name__)

FORM_KEY = "confirm_forms"  # 最終確認の画面ごとの1回限りの番号
NOTICE_KEY = "confirm_notice"  # 最終確認の画面で次に1回だけ伝えること
CLEARED_KEY = "cart_cleared_orders"  # 買った写真をカートから外し終えた注文
CHECKING_KEY = "checking_since"  # 支払いの確認を待ち始めた時刻
DUPLICATE_WAIT_SECONDS = 8
LONG_WAIT_SECONDS = 600
PREVIEW_THUMBS = 6
LOW_REMAINING = 10
RECEIPT_NUMBERS = 60

UNPAID = ("pending", "canceled")
RECEIPT_STATUSES = ("paid", "refund_pending", "refunded")


def private(view):
    """個人の画面。共有のキャッシュにも「戻る」の控えにも残さない。"""

    @wraps(view)
    def inner(request, **kwargs):
        response = view(request, **kwargs)
        add_never_cache_headers(response)
        return response

    return inner


# --- B06 カート ---

def _event(request, event_id):
    """コードで見てよい販売中のイベント。なければNone（呼び出し元がB01へ戻す）。"""
    scope = get_scope(request)
    return scope.events.filter(pk=event_id).first() if scope else None


def _drop_purchased(request, order):
    """買った写真を、そのイベントのカートから外す。注文ごとに1回だけ行い、外した枚数を返す。

    1回だけなので、あとで同じ写真をもう一度選んで買うことはできる。
    """
    done = request.session.get(CLEARED_KEY, [])
    if order.payment_status in UNPAID or order.pk in done:
        return 0
    chosen = carts.selected_ids(request, order.event)
    photos = [i.photo for i in order.items.select_related("photo__event") if str(i.photo_id) in chosen]
    for photo in photos:
        carts.remove(request, photo)
    request.session[CLEARED_KEY] = [*done, order.pk][-50:]
    return len(photos)


def _settled_previous(request, event):
    """この端末の前の注文が支払い済みで、その写真がまだカートにあれば、外してその注文を返す。"""
    order_id = request.session.get(workflows.OPEN_ORDER_KEY, {}).get(str(event.pk))
    order = Order.objects.select_related("event").filter(pk=order_id).first() if order_id else None
    return order if order and _drop_purchased(request, order) else None


def _choose_url(cart):
    """「写真を選び直す」の行き先。カートの写真が1つのアルバムのものなら、その一覧へ戻す。"""
    albums = {p.album_id for p in cart.photos}
    if len(albums) == 1:
        return reverse("photo_list", args=[albums.pop()])
    return reverse("album_list", args=[cart.event.pk])


@require_GET
@private
def cart(request, event_id):
    event = _event(request, event_id)
    if event is None:
        return redirect("code_entry")
    previous = _settled_previous(request, event)
    current = carts.load(request, event, prune=True)
    # 買った写真を外し終えた後に「戻る」で来ると、空のカートだけになる。支払いが済んでいることを伝える
    paid = openable_orders(request, event=event, limit=1) if not (previous or current.count) else []
    return render(request, "storefront/cart.html", {
        "event": event, "cart": current, "previous": previous, "choose_url": _choose_url(current),
        "paid": paid[0] if paid else None,
        "purchased": links.purchased_photo_ids(request, event),
    })


@require_POST
@private
def cart_remove(request, event_id, photo_id):
    event = _event(request, event_id)
    if event is None:
        return redirect("code_entry")
    if str(photo_id) in carts.selected_ids(request, event):
        photo = get_object_or_404(Photo.objects.select_related("event"), pk=photo_id, event=event)
        carts.remove(request, photo)
        messages.success(request, f"写真{photo.tag}をカートから外しました。")
    return redirect("cart", event_id=event.pk)


# --- B07 最終確認 ---

# よくある打ち間違い。止めずに、購入者に確かめる
DOMAIN_TYPOS = {
    **dict.fromkeys(
        ["gmial.com", "gmai.com", "gmal.com", "gamil.com", "gmaill.com", "gnail.com", "gmeil.com", "gmail.co",
         "gmail.cm", "gmail.jp", "gmail.co.jp", "gmail.ne.jp", "gmail.con", "gmail.om", "gmil.com"], "gmail.com"),
    **dict.fromkeys(["yaho.co.jp", "yahoo.co.jo", "yahoo.co", "yahoo.jp", "yahoo.ne.jp", "yafoo.co.jp",
                     "yahooo.co.jp", "yhoo.co.jp"], "yahoo.co.jp"),
    **dict.fromkeys(["docomo.co.jp", "docomo.jp", "docomo.ne.jo", "docom.ne.jp", "dokomo.ne.jp"], "docomo.ne.jp"),
    **dict.fromkeys(["ezweb.co.jp", "ezweb.jp", "ezwed.ne.jp"], "ezweb.ne.jp"),
    **dict.fromkeys(["icloud.co", "icloud.jp", "icloud.co.jp", "icloud.con", "iclould.com", "iclud.com",
                     "icoud.com"], "icloud.com"),
    **dict.fromkeys(["i.softbank.ne.jp", "i.softbank.co.jp"], "i.softbank.jp"),
}


def clean_email(raw):
    """全角、空白、句点の打ち間違いを直す。"""
    text = "".join(unicodedata.normalize("NFKC", raw or "").replace("。", ".").split())
    name, at, domain = text.rpartition("@")
    return f"{name}{at}{domain.lower()}"


def suggest_email(address):
    """打ち間違いらしい時に、正しそうなアドレスを返す。"""
    name, _, domain = address.rpartition("@")
    better = DOMAIN_TYPOS.get(domain)
    if better is None and domain.endswith((".con", ".cpm", ".vom")):
        better = domain[:-3] + "com"
    if better is None and domain.endswith((".co.jo", ".ne.jo")):
        better = domain[:-1] + "p"
    return f"{name}@{better}" if better else None


def _read_emails(post):
    """入力の確認。返す値は (メール, 入力欄に戻す値, エラー, 直す候補)。"""
    first, second = clean_email(post.get("email")), clean_email(post.get("email2"))
    suggestion = suggest_email(first)
    if suggestion and first.casefold() == second.casefold() and post.get("email_choice") == "fix":
        first = second = suggestion
        suggestion = None
    values, errors = {"email": first, "email2": second}, {}
    try:
        validate_email(first)
        if len(first) > 254:
            raise ValidationError("長すぎる")
    except ValidationError:
        errors["email"] = (
            "メールアドレスを「name@example.com」の形で入力してください。" if first
            else "メールアドレスを入力してください。"
        )
    if not second:
        errors["email2"] = "確認のため、同じメールアドレスをもう一度入力してください。"
    elif "email" not in errors and first.casefold() != second.casefold():
        errors["email2"] = "2つのメールアドレスが違います。見比べて、違うほうを直してください。"
    if not errors and suggestion and post.get("email_choice") != "keep":
        errors["email_choice"] = "メールアドレスの打ち間違いかもしれません。送り先を選んでください。"
    return first, values, errors, suggestion if not errors or "email_choice" in errors else None


def _number(post, name):
    """前の画面で見せた数。書き換えられうるので、違いを知らせるためだけに使う。"""
    value = post.get(name, "")
    return int(value) if value.isascii() and value.isdigit() and len(value) < 10 else None


def _changes(shown, cart):
    """前に見せた内容から変わったこと。"""
    lines = []
    if cart.unavailable:
        lines.append(f"写真{'、'.join(cart.unavailable)}は購入できなくなったため、カートから外しました。")
    pairs = [("枚数", "count", cart.count, "枚"), ("単価", "unit", cart.unit_price, "円"),
             ("合計", "total", cart.total, "円")]
    for label, key, now, suffix in pairs:
        before = shown.get(key)
        if before is not None and before != now:
            lines.append(f"{label}が{before:,}{suffix}から{now:,}{suffix}に変わりました。")
    return lines


def _new_form(request, event):
    """最終確認の画面ごとに、1回限りの番号を渡す。"""
    token = secrets.token_urlsafe(16)
    forms = request.session.get(FORM_KEY, {})
    request.session[FORM_KEY] = dict([*forms.items(), (token, f"new:{event.pk}")][-10:])
    return token


def _claim_form(request, event, token):
    """番号を使う。返す値は "claimed"（この要求が進める）か、すでに使われた後の状態。

    同時に2回届いても片方だけが進めるよう、番号ごとにDBで順番を付け、セッションを読み直して確かめる。
    """
    if token not in request.session.get(FORM_KEY, {}):
        return None  # この端末に渡していない番号（NUL文字などを含む）は、DBに渡さない
    with transaction.atomic():
        with connection.cursor() as c:
            c.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"confirm:{token}"])
        saved = type(request.session)(request.session.session_key)
        forms = saved.get(FORM_KEY, {})
        state = forms.get(token)
        if state != f"new:{event.pk}":
            return state
        forms[token] = "working"
        saved[FORM_KEY] = forms
        saved.save()
    _set_form(request, token, "working")
    return "claimed"


def _set_form(request, token, state):
    request.session[FORM_KEY] = {**request.session.get(FORM_KEY, {}), token: state}
    request.session.save()


def _await_form(request, token):
    """同じ画面からの1回目が終わるまで待ち、できた注文を返す。作られなければNone。"""
    until = time.monotonic() + DUPLICATE_WAIT_SECONDS
    while True:
        state = type(request.session)(request.session.session_key).get(FORM_KEY, {}).get(token)
        if isinstance(state, int):
            return Order.objects.select_related("payment", "event").filter(pk=state).first()
        if state != "working" or time.monotonic() > until:
            return None
        time.sleep(0.25)


def _same_order_url(order, email, shown_total, chosen):
    """2回目の送信が1回目と同じ内容なら、1回目の注文の行き先。"""
    if order is None or order.payment_status == "canceled":
        return None
    if order.payment_status != "pending":
        return _return_url(order)
    photos = {str(i) for i in order.items.values_list("photo_id", flat=True)}
    if order.buyer_email != email or order.total != shown_total or photos != chosen:
        return None
    try:
        return get_gateway().retrieve_session(order.payment.checkout_session_id).url or _return_url(order)
    except stripe.StripeError:
        return _return_url(order)


def _return_url(order):
    return f"{reverse('checkout_return')}?order={order.number}"


def _order_url(order, *, previous=False):
    return reverse("order_detail", args=[order.number]) + ("?previous=1" if previous else "")


@require_http_methods(["GET", "POST"])
@private
def confirm(request, event_id):
    event = _event(request, event_id)
    if event is None:
        return redirect("code_entry")
    if request.method == "POST":
        return _confirm_post(request, event)
    previous = _settled_previous(request, event)
    if previous:
        return redirect(_order_url(previous, previous=True))
    page = request.session.pop(NOTICE_KEY, None) or {}
    if page.pop("event", None) != str(event.pk):
        page = {"values": _pending_email(request, event)}
    return _confirm_page(request, event, **page)


def _back_to_form(request, event, **page):
    """入力の画面へ戻す。

    POSTの応答として画面を出すと、支払い画面から「戻る」で戻った時にブラウザのエラーになる。
    そのため、伝える内容をセッションに預けて転送し、次の表示で消す。
    """
    request.session[NOTICE_KEY] = {"event": str(event.pk), **page}
    return redirect("confirm", event_id=event.pk)


def _pending_email(request, event):
    """支払い画面から戻った時に、入力し直さずに済むようにする。"""
    order_id = request.session.get(workflows.OPEN_ORDER_KEY, {}).get(str(event.pk))
    order = Order.objects.filter(pk=order_id, payment_status="pending").first() if order_id else None
    return {"email": order.buyer_email, "email2": order.buyer_email} if order else {}


def _confirm_page(request, event, *, shown=None, values=None, errors=None, suggestion=None, problem=""):
    current = carts.load(request, event)
    if not current.count:
        return redirect("cart", event_id=event.pk)  # 外した写真はカートの画面で知らせる
    if current.unavailable:
        carts.load(request, event, prune=True)
    return render(request, "storefront/confirm.html", {
        "event": event, "cart": current, "terms": workflows.confirmation_terms(event),
        "first_photos": current.photos[:PREVIEW_THUMBS], "more_photos": current.photos[PREVIEW_THUMBS:],
        "changes": _changes(shown or {}, current), "values": values or {}, "errors": errors or {},
        "suggestion": suggestion, "problem": problem, "form_token": _new_form(request, event),
        "purchased": links.purchased_photo_ids(request, event),
    })


def _confirm_post(request, event):
    shown = {key: _number(request.POST, f"shown_{key}") for key in ("total", "count", "unit")}
    email, values, errors, suggestion = _read_emails(request.POST)
    page = {"shown": shown, "values": values}
    if errors:
        return _back_to_form(request, event, **page, errors=errors, suggestion=suggestion)

    token = request.POST.get("form_token", "")
    state = _claim_form(request, event, token)
    if state != "claimed":
        order = _await_form(request, token) if state else None
        # 1回目が書いた権限を古い内容で消さないよう、読み直したセッションに替える
        request.session = type(request.session)(request.session.session_key)
        url = _same_order_url(order, email, shown["total"], carts.selected_ids(request, event))
        if url:
            return redirect(url)
        return _back_to_form(request, event, **page, problem="reopened")

    previous = _settled_previous(request, event)
    if previous:
        return redirect(_order_url(previous, previous=True))
    outcome = "ended"
    try:
        order, url = workflows.place_order(request, event, email, shown["total"])
        outcome = order.pk
        return redirect(url)
    except workflows.TotalChanged:
        return _back_to_form(request, event, **page, problem="changed")
    except workflows.AlreadyPaid as exc:
        _drop_purchased(request, exc.order)
        return redirect(_order_url(exc.order, previous=True))
    except (workflows.CheckoutUnavailable, stripe.StripeError) as exc:
        logger.warning("支払い画面を作れなかった: %s", type(exc.__cause__ or exc).__name__)
        return _back_to_form(request, event, **page, problem="unavailable")
    finally:
        _set_form(request, token, outcome)


# --- 注文の権限 ---

def _unavailable(request, *, link=False):
    """見る権限のない注文。注文があるかどうかは知らせない。"""
    return render(request, "storefront/order_unavailable.html", {
        "link": link, "orders": openable_orders(request),
    }, status=404)


@require_GET
@private
def open_order_link(request, token):
    order = links.open_link(request, token)
    if order is None:
        return _unavailable(request, link=True)
    request.session.cycle_key()
    response = redirect("order_detail", number=order.number)
    response["Referrer-Policy"] = "no-referrer"
    return response


# --- B08 支払い結果 ---

def _settle(order):
    """支払い画面の状態を取り直す。通信に失敗したら、まだ確認中として扱う。"""
    payment = order.payment
    if payment.status not in ("creating", "open") or not payment.checkout_session_id:
        return
    if payment.last_synced_at and timezone.now() - payment.last_synced_at < timedelta(seconds=2):
        return
    try:
        workflows.settle_payment(payment.checkout_session_id)
    except (stripe.StripeError, workflows.UnknownPayment, OSError) as exc:
        logger.warning("支払いを確認できなかった（注文 %s）: %s", order.number, type(exc).__name__)
        return
    order.refresh_from_db()


def _received_only(order):
    """支払いは受け取ったが、写真をまだ渡せていない注文。"""
    return order.payment_status == "paid" and order.fulfillment_status == "unfulfilled"


@require_GET
@private
def checkout_return(request):
    order = find_order(request, request.GET.get("order", ""))
    if order is None:
        return _unavailable(request)
    if order.payment_status == "pending":
        _settle(order)
    if "poll" in request.GET:
        return _poll(request, order)
    _drop_purchased(request, order)
    if order.payment_status not in UNPAID and not _received_only(order):
        return redirect(_order_url(order))
    context = {"order": order, "items": _items(order)[:3], **_previous(request, order)}
    if order.payment_status == "pending":
        context |= {"state": "checking", "late": _waited(request, order, start=True) >= LONG_WAIT_SECONDS}
    elif order.payment_status == "canceled":
        context |= {"state": "canceled", "can_buy": _event(request, order.event_id) is not None}
    else:
        context["state"] = "received"
    return render(request, "storefront/checkout_status.html", context)


def _waited(request, order, *, start=False):
    """この画面で待っている秒数。"""
    since = request.session.get(CHECKING_KEY, {})
    if start and str(order.pk) not in since:
        since = dict([*since.items(), (str(order.pk), int(time.time()))][-20:])
        request.session[CHECKING_KEY] = since
    return time.time() - since.get(str(order.pk), time.time())


def _poll(request, order):
    """自動更新。変化がなければ何も返さず、読み上げの邪魔をしない。"""
    if order.payment_status != "pending":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = _return_url(order)
        return response
    if _waited(request, order) >= LONG_WAIT_SECONDS and request.GET["poll"] != "late":
        return render(request, "storefront/_checking_poll.html", {"order": order, "late": True})
    return HttpResponse(status=204)


# --- B09 注文ページ ---

def _items(order):
    items = list(order.items.select_related("photo", "grant"))
    for item in items:
        item.order = order
        item.state = delivery.grant_state(item)
        if item.state != delivery.PHOTO_DELETED and not item.photo.delivery_key:
            item.state = delivery.PHOTO_DELETED  # 保存期限を過ぎてファイルを消した写真
    return items


def _previous(request, order):
    """「前の注文を表示している」の案内に使う値。"""
    if request.GET.get("previous") != "1":
        return {"previous": False}
    event = _event(request, order.event_id)
    return {
        "previous": True, "can_buy": event is not None,
        "cart_count": carts.load(request, event).count if event else 0,
    }


def _headline(order, items):
    """画面の見出しを決める状態。"""
    if order.payment_status in ("refunded", "charged_back", "refund_pending"):
        return order.payment_status
    states = {i.state for i in items}
    if delivery.OK in states:
        return delivery.OK
    left = states - {delivery.PHOTO_DELETED}
    if not left:
        return delivery.PHOTO_DELETED
    # 明細で理由が分かれる時は、購入者が自分で解決できないものから伝える
    return next(s for s in (delivery.STOPPED, delivery.NOT_READY, delivery.EXPIRED, delivery.USED_UP) if s in left)


@require_GET
@private
def order_detail(request, number):
    order = find_order(request, number)
    if order is None:
        return _unavailable(request)
    previous = _previous(request, order)
    if order.payment_status in UNPAID or _received_only(order):
        return redirect(_return_url(order) + ("&previous=1" if previous["previous"] else ""))
    items = _items(order)
    live = [i.grant for i in items if i.state == delivery.OK]
    dated = [i.grant for i in items if getattr(i, "grant", None)]
    mail = order.emails.filter(kind__in=["order_paid", "link_resent"]).order_by("-created_at").first()
    return render(request, "storefront/order.html", {
        "order": order, "items": items, "headline": _headline(order, items),
        "expires_at": min((g.expires_at for g in live or dated), default=None),
        "max_count": min((g.max_count for g in live or dated), default=None),
        "low_remaining": LOW_REMAINING, "email": mask_email(order.buyer_email), "mail": mail,
        "refunded": _refunded_total(order), "has_receipt": order.payment_status in RECEIPT_STATUSES,
        "is_iphone": "iPhone" in request.headers.get("User-Agent", ""), **previous,
    })


def _refunded_total(order):
    return order.payment.refunds.filter(status="succeeded").aggregate(s=Sum("amount"))["s"] or 0


def _item(order, item_id):
    item = next((i for i in _items(order) if i.pk == item_id), None)
    if item is None:
        raise Http404
    return item


@require_GET
@private
def order_thumb(request, number, item_id):
    order = find_order(request, number)
    if order is None:
        raise Http404
    item = _item(order, item_id)
    photo = item.photo
    # 支払う前は、まだコードで見てよい写真だけ
    allowed = order.payment_status not in UNPAID or get_scope(request).photos().filter(pk=photo.pk).exists()
    if item.state == delivery.PHOTO_DELETED or not photo.thumb_key or not allowed:
        raise Http404
    return redirect(storage.signed_get_url(photo.thumb_key))


def _download_name(item):
    event = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", item.order.event.name).strip(" ._")
    return f"{event[:60] or '写真'}_{item.tag}.jpg"


BLOCKED_STATUS = {delivery.EXPIRED: 410, delivery.PHOTO_DELETED: 410, delivery.NOT_READY: 409}


@require_POST
@private
def download(request, number, item_id):
    order = find_order(request, number)
    if order is None:
        return _unavailable(request)
    item = _item(order, item_id)
    if item.state == delivery.OK and delivery.claim_download(item):
        audit.record("download", item, actor="buyer")
        url = storage.signed_get_url(item.photo.delivery_key, download_as=_download_name(item))
        return HttpResponseRedirect(url, status=303)
    if item.state == delivery.OK:  # 確かめてから回数を増やすまでの間に、状態が変わった
        order.refresh_from_db()
        item = _item(order, item_id)
    return render(request, "storefront/download_blocked.html", {
        "order": order, "item": item, "state": item.state,
    }, status=BLOCKED_STATUS.get(item.state, 403))


# --- B10 領収書 ---

@require_GET
@private
def receipt(request, number):
    order = find_order(request, number)
    if order is None:
        return _unavailable(request)
    if order.payment_status not in RECEIPT_STATUSES or not order.paid_at:
        return redirect(_order_url(order))
    items = list(order.items.all())
    rates, lines = defaultdict(int), defaultdict(int)
    for item in items:
        rates[item.tax_rate_bp] += item.line_total
        lines[item.product_name, item.unit_price] += item.quantity
    return render(request, "storefront/receipt.html", {
        "order": order,
        "rates": [
            {"percent": f"{bp / 100:g}", "total": total, "tax": tax_included(total, bp)}
            for bp, total in sorted(rates.items(), reverse=True)
        ],
        "lines": [{"name": n, "price": p, "count": c, "total": p * c} for (n, p), c in lines.items()],
        "count": sum(i.quantity for i in items),
        "tags": [i.tag for i in items[:RECEIPT_NUMBERS]], "more": max(0, len(items) - RECEIPT_NUMBERS),
        "refunded": _refunded_total(order),
    })
