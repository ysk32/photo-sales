"""カート。セッションに写真IDだけを持ち、価格は毎回サーバーで計算する（R3）。"""

from dataclasses import dataclass, field

from photosales.access.services import get_scope
from photosales.catalog.models import Photo

SESSION_KEY = "carts"


def tax_included(total, rate_bp):
    """税込の合計に含まれる税額。端数処理は税率ごとに1回だけ（切り捨て）。"""
    return total * rate_bp // (10000 + rate_bp)


@dataclass
class CartView:
    event: object
    product: object
    photos: list = field(default_factory=list)
    unavailable: list = field(default_factory=list)  # 買えなくなった写真の番号札

    @property
    def count(self):
        return len(self.photos)

    @property
    def unit_price(self):
        return self.product.price if self.product else 0

    @property
    def total(self):
        return self.count * self.unit_price

    @property
    def tax(self):
        return tax_included(self.total, self.product.tax_rate_bp) if self.product else 0


def _ids(request, event):
    return request.session.get(SESSION_KEY, {}).get(str(event.pk), [])


def _store(request, event, ids):
    carts = request.session.get(SESSION_KEY, {})
    carts[str(event.pk)] = ids
    request.session[SESSION_KEY] = carts


def selected_ids(request, event):
    """選んでいる写真のID（文字列の集合）。"""
    return set(_ids(request, event))


def add(request, photo):
    """見てよい写真だけを足す。範囲外ならFalse。"""
    if not get_scope(request).photos().filter(pk=photo.pk).exists():
        return False
    ids = _ids(request, photo.event)
    if str(photo.pk) not in ids:
        _store(request, photo.event, [*ids, str(photo.pk)])
    return True


def remove(request, photo):
    _store(request, photo.event, [i for i in _ids(request, photo.event) if i != str(photo.pk)])


def clear(request, event):
    _store(request, event, [])


def load(request, event, *, prune=False):
    """今のカート。prune=Trueなら、買えなくなった写真をカートから外す。"""
    ids = _ids(request, event)
    product = event.download_product
    found = {
        str(p.pk): p
        for p in get_scope(request).photos().filter(pk__in=ids, event=event).select_related("album")
    } if product else {}
    gone = [i for i in ids if i not in found]
    cart = CartView(event, product, sorted(found.values(), key=lambda p: p.number))
    if gone:
        cart.unavailable = [p.tag for p in Photo.objects.filter(pk__in=gone, event=event).order_by("number")]
        if prune:
            _store(request, event, [i for i in ids if i in found])
    return cart
