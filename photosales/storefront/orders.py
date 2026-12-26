"""購入者の画面で使う、この端末で開ける注文の調べ方。"""

import re

from photosales.ordering import links
from photosales.ordering.models import Order

# ordering.services.new_order_number の形。違う文字列（NUL文字など）はDBに渡さない
NUMBER = re.compile(r"[0-9]{8}-[2-9A-Z]{6}")


def find_order(request, number):
    """この端末で見てよい注文。形の違う番号も、見る権限のない注文と同じくNone。"""
    return links.order_for_request(request, number) if NUMBER.fullmatch(number) else None


def openable_orders(request, *, event=None, photo=None, limit=5):
    """この端末で今開ける、支払いのあった注文。新しい順。eventとphotoを渡すと、支払い済みのものに絞る。"""
    ids = [int(k) for k in request.session.get(links.SESSION_KEY, {})]
    if not ids:
        return []
    rows = Order.objects.filter(pk__in=ids).exclude(payment_status__in=["pending", "canceled"])
    if event is not None:
        rows = rows.filter(event=event, payment_status="paid")
    if photo is not None:
        rows = rows.filter(items__photo=photo, payment_status="paid")
    found = []
    for number in rows.order_by("-pk").values_list("number", flat=True):
        order = links.order_for_request(request, number)  # リンクの失効を毎回確かめる
        if order:
            found.append(order)
        if len(found) == limit:
            break
    return found
