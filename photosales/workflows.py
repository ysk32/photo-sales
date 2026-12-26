"""複数のモジュールにまたがる処理。画面とジョブは、注文・支払い・削除をここから呼ぶ。

ロックの順は「注文 → 写真」。Stripeと通信している間はDBのロックを持たない。
"""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from photosales.access.services import get_scope
from photosales.catalog.models import DeletionRequest, Event, Photo
from photosales.core.models import SiteSettings
from photosales.core.transitions import move
from photosales.delivery.models import DownloadGrant
from photosales.delivery.services import create_grants
from photosales.ordering import cart as carts
from photosales.ordering import links
from photosales.ordering.models import Order, OrderItem
from photosales.ordering.services import new_order_number, queue_email
from photosales.payment.gateway import get_gateway
from photosales.payment.models import Dispute, Payment, Refund

CHECKOUT_MINUTES = 35  # Stripeの下限が30分なので、少し余裕を足す
DISPUTE_WON = {"won", "warning_closed", "prevented"}
MAX_REFETCH = 5
OPEN_ORDER_KEY = "open_orders"


class UnknownPayment(Exception):
    pass


class ConcurrentSync(Exception):
    """取り直しが続けて競合した。ジョブの再試行に任せる。"""


class TotalChanged(Exception):
    """画面で見せた総額と、今の総額が違う。注文は作っていない。"""


class CheckoutUnavailable(Exception):
    """支払い画面を作れなかった。新しい注文は残っておらず、請求はない。"""


class AlreadyPaid(Exception):
    """前の注文がすでに支払い済みだった。新しい注文は作っていない。"""

    def __init__(self, order):
        self.order = order


class PublishBlocked(Exception):
    """公開の条件を満たさない。reasonsに理由の一覧。"""

    def __init__(self, reasons):
        super().__init__("、".join(reasons))
        self.reasons = reasons


# --- 注文 ---

def confirmation_terms(event):
    """最終確認（B07）で見せる条件。注文にも同じものを控える。"""
    site = SiteSettings.load()
    return {
        "sales_end_at": event.sales_end_at.isoformat(),
        "download_days": site.download_days,
        "download_max_count": site.download_max_count,
        "refund_policy_text": site.refund_policy_text,
        "payment_method": "クレジットカード",
    }


def place_order(request, event, email, shown_total):
    """カートから注文を作り、(注文, 支払い画面のURL) を返す。

    前の注文の支払い画面が残っていれば、先に使えなくする。
    """
    _close_previous(request, event)
    cart = carts.load(request, event)
    if not cart.count or cart.unavailable or cart.total != shown_total:
        raise TotalChanged
    site, scope = SiteSettings.load(), get_scope(request)
    with transaction.atomic():
        order = Order.objects.create(
            number=new_order_number(), event=event, buyer_email=email, total=cart.total,
            tax_amount=cart.tax, seller_name=site.seller_name, invoice_number=site.invoice_number or None,
            confirmation=confirmation_terms(event),
        )
        OrderItem.objects.bulk_create(
            OrderItem(
                order=order, photo=p, access_code=scope.code_for(p), product=cart.product,
                product_name=cart.product.name, photo_number=p.number, unit_price=cart.product.price,
                tax_rate_bp=cart.product.tax_rate_bp, line_total=cart.product.price,
            )
            for p in cart.photos
        )
        expires_at = timezone.now() + timedelta(minutes=CHECKOUT_MINUTES)
        payment = Payment.objects.create(
            order=order, amount=order.total, livemode=settings.STRIPE_LIVEMODE, expires_at=expires_at
        )
    try:
        session = get_gateway().create_session(
            payment,
            success_url=f"{settings.SITE_URL}/checkout/return/?order={order.number}",
            cancel_url=f"{settings.SITE_URL}/e/{event.pk}/cart/",
            expires_at=expires_at,
        )
    except Exception as exc:
        with transaction.atomic():
            order, payment = _lock(order.pk)
            move(payment, "status", "failed", Payment.TRANSITIONS)
            move(order, "payment_status", "canceled", Order.PAYMENT_TRANSITIONS)
            payment.save()
            order.save()
        raise CheckoutUnavailable from exc
    with transaction.atomic():
        order, payment = _lock(order.pk)
        # 保存より先に通知が届いて、すでに進んでいることがある
        if payment.status == "creating":
            payment.checkout_session_id = session.id
            move(payment, "status", "open", Payment.TRANSITIONS)
            payment.save()
    links.grant_purchaser(request, order)
    request.session[OPEN_ORDER_KEY] = {**request.session.get(OPEN_ORDER_KEY, {}), str(event.pk): order.pk}
    return order, session.url


def _close_previous(request, event):
    order_id = request.session.get(OPEN_ORDER_KEY, {}).get(str(event.pk))
    payment = Payment.objects.filter(order_id=order_id, status="open").first() if order_id else None
    if payment is None:
        return
    try:
        get_gateway().expire_session(payment.checkout_session_id)
        payment = settle_payment(payment.checkout_session_id)
    except Exception as exc:
        # 前の支払い画面が使えるままだと二重払いになりうるので、新しい注文は作らない
        raise CheckoutUnavailable from exc
    if payment.status == "succeeded":
        raise AlreadyPaid(Order.objects.get(pk=order_id))


# --- 支払いの確定（履行） ---

def _lock(order_id):
    order = Order.objects.select_for_update().get(pk=order_id)
    return order, Payment.objects.get(order_id=order_id)


def settle_payment(checkout_session_id):
    """Stripeから取り直し、支払い済みなら一度だけ履行する。何度呼んでもよい。"""
    session = get_gateway().retrieve_session(checkout_session_id)
    with transaction.atomic():
        # 通知がセッションIDの保存より先に届くことがあるので、注文番号でも探す
        found = (
            Payment.objects.filter(checkout_session_id=session.id).first()
            or Payment.objects.filter(order__number=session.order_number, checkout_session_id=None).first()
        )
        if found is None:
            raise UnknownPayment(session.id)
        order, payment = _lock(found.order_id)
        if payment.status in ("succeeded", "expired", "failed"):
            return payment
        now = timezone.now()
        payment.checkout_session_id = session.id
        payment.last_synced_at = now

        if session.status == "expired":
            move(payment, "status", "expired", Payment.TRANSITIONS)
            move(order, "payment_status", "canceled", Order.PAYMENT_TRANSITIONS)
            payment.save()
            order.save()
            return payment
        if session.payment_status != "paid":
            payment.save()
            return payment

        move(payment, "status", "succeeded", Payment.TRANSITIONS)
        payment.payment_intent_id = session.payment_intent_id
        payment.succeeded_at = now
        payment.save()
        move(order, "payment_status", "paid", Order.PAYMENT_TRANSITIONS)
        order.paid_at = now

        if (session.amount_total, session.currency, session.order_number, session.livemode) != (
            payment.amount, payment.currency, order.number, payment.livemode,
        ):
            _attention(order, "payment_mismatch")
            order.save()
            return payment

        # 同時に進む写真の削除と順番を付ける
        list(Photo.objects.select_for_update().filter(order_items__order=order).order_by("pk"))
        if create_grants(order, now):
            _attention(order, "photo_deleted")
        move(order, "fulfillment_status", "fulfilled", Order.FULFILLMENT_TRANSITIONS)
        order.fulfilled_at = now
        order.save()
        queue_email(order, "order_paid")
        return payment


def _attention(order, reason):
    """要対応にして、運営者へ知らせる（M04）。個人情報は書かない。"""
    if order.attention_reason == reason:
        return
    order.attention_reason = reason
    address = SiteSettings.load().email
    if address:
        queue_email(None, "operator_alert", to_email=address)


# --- 返金と異議申立て ---

def sync_reversals(payment_id):
    """返金と異議申立てをすべて取り直して、注文の状態を計算し直す。

    古い情報で新しい状態を上書きしないよう、取り直す前に読んだ sync_version が
    ロック後も同じ時だけ書き込む。違えば取り直す。
    """
    gateway = get_gateway()
    for _ in range(MAX_REFETCH):
        seen = Payment.objects.get(pk=payment_id)
        refunds = gateway.list_refunds(seen.payment_intent_id)
        disputes = gateway.list_disputes(seen.payment_intent_id)
        with transaction.atomic():
            order, payment = _lock(seen.order_id)
            if payment.sync_version != seen.sync_version:
                continue
            _apply_reversals(order, payment, refunds, disputes)
            payment.sync_version += 1
            payment.last_synced_at = timezone.now()
            payment.save(update_fields=["sync_version", "last_synced_at"])
            order.save()
            return order
    raise ConcurrentSync(payment_id)


def _apply_reversals(order, payment, refunds, disputes):
    before = dict(payment.refunds.values_list("provider_refund_id", "status"))
    for r in refunds:
        Refund.objects.update_or_create(
            provider_refund_id=r.id, defaults={"payment": payment, "amount": r.amount, "status": r.status}
        )
    for d in disputes:
        closed = d.status in DISPUTE_WON | {"lost"}
        row, _ = Dispute.objects.update_or_create(
            provider_dispute_id=d.id, defaults={"payment": payment, "status": d.status}
        )
        if closed and row.closed_at is None:
            row.closed_at = timezone.now()
            row.save()
    newly_failed = any(r.status in ("failed", "canceled") and before.get(r.id) != r.status for r in refunds)
    alive = [r for r in refunds if r.status in ("succeeded", "pending", "requires_action")]
    full = sum(r.amount for r in alive) >= payment.amount
    lost = any(d.status == "lost" for d in disputes)
    open_dispute = any(d.status not in DISPUTE_WON | {"lost"} for d in disputes)

    if order.payment_status in ("refunded", "charged_back"):
        # 完了後に返金が失敗することがある。DLは戻さず、運営者に知らせる
        if newly_failed:
            _attention(order, "refund_failed")
        return

    if lost:
        move(order, "payment_status", "charged_back", Order.PAYMENT_TRANSITIONS)
    elif full and all(r.status == "succeeded" for r in alive):
        move(order, "payment_status", "refunded", Order.PAYMENT_TRANSITIONS)
        queue_email(order, "refunded")
    elif full:
        move(order, "payment_status", "refund_pending", Order.PAYMENT_TRANSITIONS)
    else:
        move(order, "payment_status", "paid", Order.PAYMENT_TRANSITIONS)
        if newly_failed:
            order.manual_hold = True
            _attention(order, "refund_failed")
        elif alive and not open_dispute:
            _attention(order, "partial_refund")
    if open_dispute:
        _attention(order, "dispute")
    _recompute_fulfillment(order, open_dispute)


def _recompute_fulfillment(order, open_dispute):
    if order.payment_status in ("refunded", "charged_back"):
        move(order, "fulfillment_status", "revoked", Order.FULFILLMENT_TRANSITIONS)
    elif order.fulfillment_status in ("fulfilled", "suspended"):
        stop = order.payment_status == "refund_pending" or open_dispute or order.manual_hold
        move(order, "fulfillment_status", "suspended" if stop else "fulfilled", Order.FULFILLMENT_TRANSITIONS)


def handle_event(event):
    """通知1件を処理する。通知の中身は使わず、種類とIDだけを手がかりにする。"""
    session_id = get_gateway().session_id_for(event.type, event.object_id)
    if session_id is None:
        return "ignored"
    payment = settle_payment(session_id)
    if not event.type.startswith("checkout.session.") and payment.status == "succeeded":
        sync_reversals(payment.pk)
    return "processed"


# --- 運営者の操作（A11） ---

@transaction.atomic
def set_manual_hold(order, hold):
    """DLの停止と再開。ほかの停止の理由が残っていれば、再開しても止まったまま。"""
    order, payment = _lock(order.pk)
    order.manual_hold = hold
    open_dispute = payment.disputes.exclude(status__in=DISPUTE_WON | {"lost"}).exists()
    _recompute_fulfillment(order, open_dispute)
    order.save()
    return order


@transaction.atomic
def resend_link(order, *, new_email=None):
    """古いリンクをすべて失効させ、新しいリンクを送る。宛先の訂正もここで行う。"""
    order, _ = _lock(order.pk)
    if new_email:
        order.buyer_email = new_email
        order.save()
    links.revoke_links(order)
    return queue_email(order, "link_resent")


def resolve_attention(order):
    Order.objects.filter(pk=order.pk).update(attention_reason=None)


@transaction.atomic
def extend_grants(order, *, days=None, reset_count=False):
    """期限を今からdays日に延ばす。reset_count=Trueなら使った回数を0に戻す。"""
    _lock(order.pk)
    grants = DownloadGrant.objects.filter(order_item__order=order, revoked_at=None)
    if days:
        until = timezone.now() + timedelta(days=days)
        grants.filter(expires_at__lt=until).update(expires_at=until)
    if reset_count:
        grants.update(used_count=0)


# --- 写真とイベント ---

@transaction.atomic
def delete_photo(photo):
    """写真を削除する。購入済みのDLも止め、期限内の注文を要対応にする。元に戻せない。"""
    from photosales.imaging.tasks import purge_photo_files

    orders = list(
        Order.objects.select_for_update()
        .filter(pk__in=OrderItem.objects.filter(photo=photo).values("order_id")).order_by("pk")
    )
    photo = Photo.objects.select_for_update().get(pk=photo.pk)
    if photo.visibility == "deleted":
        return photo
    now = timezone.now()
    for order in orders:
        live = DownloadGrant.objects.filter(
            order_item__order=order, order_item__photo=photo, revoked_at=None, expires_at__gt=now
        )
        if order.payment_status in ("paid", "refund_pending") and live.exists():
            _attention(order, "photo_deleted")
            order.save()
    DownloadGrant.objects.filter(order_item__photo=photo, revoked_at=None).update(revoked_at=now)
    move(photo, "visibility", "deleted", Photo.VISIBILITY_TRANSITIONS)
    photo.deleted_at = now
    photo.original_filename = ""
    photo.save()
    purge_photo_files.defer(photo_id=str(photo.pk))
    return photo


@transaction.atomic
def set_visibility(photo, visible):
    """公開と非公開。公開できるのは処理済みの写真だけ。"""
    photo = Photo.objects.select_for_update().get(pk=photo.pk)
    move(photo, "visibility", "visible" if visible else "hidden", Photo.VISIBILITY_TRANSITIONS)
    photo.save()
    return photo


@transaction.atomic
def close_deletion_request(req, status, user):
    """削除依頼を対応済み（done）か却下（rejected）にする。写真の操作は先に済ませておく。"""
    req = DeletionRequest.objects.select_for_update().get(pk=req.pk)
    move(req, "status", status, DeletionRequest.TRANSITIONS)
    req.handled_by, req.handled_at = user, timezone.now()
    req.save()
    return req


def publish_blockers(event):
    """公開できない理由の一覧。空なら公開できる。"""
    reasons = []
    if not event.photos.filter(visibility="visible").exists():
        reasons.append("公開中の写真がありません")
    if event.download_product is None:
        reasons.append("価格表に販売中の商品がありません")
    if event.sales_end_at <= timezone.now():
        reasons.append("販売終了の日時が過ぎています")
    missing = SiteSettings.load().missing_fields()
    if missing:
        reasons.append(f"サイト設定が空です: {'・'.join(missing)}")
    return reasons


@transaction.atomic
def change_event_status(event, new):
    """公開（published）、公開の取り消し（draft）、販売終了（closed）。"""
    event = Event.objects.select_for_update().get(pk=event.pk)
    if new == "published" and event.status != "published":
        reasons = publish_blockers(event)
        if reasons:
            raise PublishBlocked(reasons)
    if new == "draft" and event.orders.exists():
        raise PublishBlocked(["注文があるため、準備中には戻せません。販売終了にしてください"])
    move(event, "status", new, Event.TRANSITIONS)
    event.save()
    return event
