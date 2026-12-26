"""注文リンク。DBにはハッシュだけを置く（R8）。"""

import hashlib
import secrets

from django.utils import timezone

from .models import Order, OrderLink

SESSION_KEY = "orders"


def _hash(token):
    return hashlib.sha256(token.encode()).digest()


def create_link(order):
    """新しいリンクのトークンを返す。先に届いたリンクは無効にしない。"""
    token = secrets.token_urlsafe(32)
    OrderLink.objects.create(order=order, token_hash=_hash(token))
    return token


def revoke_links(order):
    """運営者がリンクを再送する時だけ呼ぶ。"""
    order.links.filter(revoked_at=None).update(revoked_at=timezone.now())


def open_link(request, token):
    """リンクから開いた注文。使えないリンクならNone。"""
    link = OrderLink.objects.filter(token_hash=_hash(token), revoked_at=None).select_related("order").first()
    if link is None:
        return None
    _grant(request, link.order, link.pk)
    return link.order


def grant_purchaser(request, order):
    """注文した本人のセッションに、注文ページを開く権限を付ける。"""
    _grant(request, order, 0)


def _grant(request, order, link_id):
    orders = request.session.get(SESSION_KEY, {})
    # 本人の権限（0）を、リンクの権限で上書きしない
    if orders.get(str(order.pk)) != 0:
        orders[str(order.pk)] = link_id
    request.session[SESSION_KEY] = orders


def order_for_request(request, number):
    """このセッションで見てよい注文。なければNone。失効したリンクの権限は、次の要求から効かない。"""
    order = Order.objects.filter(number=number).select_related("event").first()
    if order is None:
        return None
    link_id = request.session.get(SESSION_KEY, {}).get(str(order.pk))
    if link_id is None:
        return None
    if link_id and not order.links.filter(pk=link_id, revoked_at=None).exists():
        return None
    return order


def purchased_photo_ids(request, event):
    """この端末で購入済みの写真のID（文字列の集合）。一覧の印に使う。"""
    ids = [int(k) for k in request.session.get(SESSION_KEY, {})]
    rows = Order.objects.filter(pk__in=ids, event=event, payment_status="paid")
    return {str(i) for i in rows.values_list("items__photo_id", flat=True) if i}
