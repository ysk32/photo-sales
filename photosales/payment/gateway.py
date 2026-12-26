"""Stripeとの境界。業務側はここで定義した値だけを見る。"""

from collections import Counter
from dataclasses import dataclass

import stripe
from django.conf import settings
from django.utils.module_loading import import_string

MAX_LINES = 100  # Stripeの明細の上限


@dataclass(frozen=True)
class Session:
    id: str
    status: str  # open / complete / expired
    payment_status: str  # paid / unpaid / no_payment_required
    amount_total: int
    currency: str
    order_number: str | None
    payment_intent_id: str | None
    livemode: bool
    url: str | None = None


@dataclass(frozen=True)
class RefundInfo:
    id: str
    amount: int
    status: str


@dataclass(frozen=True)
class DisputeInfo:
    id: str
    status: str


class StripeGateway:
    def __init__(self):
        options = {"max_network_retries": 2}
        if settings.STRIPE_API_BASE:
            options["base_addresses"] = {"api": settings.STRIPE_API_BASE}
        self.client = stripe.StripeClient(settings.STRIPE_API_KEY, **options)

    def create_session(self, payment, *, success_url, cancel_url, expires_at):
        order = payment.order
        s = self.client.v1.checkout.sessions.create(
            params={
                "mode": "payment",
                # 2026-12-16.endive では payment_method_types ではない（試作で確認）
                "allowed_payment_method_types": ["card"],
                "client_reference_id": order.number,
                "customer_email": order.buyer_email,
                "expires_at": int(expires_at.timestamp()),
                "success_url": success_url,
                "cancel_url": cancel_url,
                "line_items": self._lines(list(order.items.all())),
            },
            options={"idempotency_key": str(payment.idempotency_key)},
        )
        return self._session(s)

    @staticmethod
    def _lines(items):
        """支払い画面の明細。写真ごとに1行。上限を超える時は、商品と単価ごとに枚数でまとめる。"""
        rows = [(f"{i.product_name}　写真 {i.tag}", i.unit_price, i.quantity) for i in items]
        if len(rows) > MAX_LINES:
            counts = Counter()
            for i in items:
                counts[i.product_name, i.unit_price] += i.quantity
            rows = [(name, price, count) for (name, price), count in counts.items()]
        return [
            {
                "quantity": quantity,
                "price_data": {"currency": "jpy", "unit_amount": price, "product_data": {"name": name}},
            }
            for name, price, quantity in rows
        ]

    def retrieve_session(self, session_id):
        return self._session(self.client.v1.checkout.sessions.retrieve(session_id))

    def expire_session(self, session_id):
        """支払い画面を使えなくする。すでに支払い済み・期限切れなら何もしない。"""
        try:
            self.client.v1.checkout.sessions.expire(session_id)
        except stripe.InvalidRequestError:
            pass
        return self.retrieve_session(session_id)

    def session_id_for(self, event_type, object_id):
        """通知の対象から、支払い画面（Checkout Session）のIDを求める。

        返金が支払いの通知より先に届くと、こちらはまだpayment_intentを知らない。
        そのためStripe側に問い合わせて結び付ける。
        """
        if event_type.startswith("checkout.session."):
            return object_id
        if event_type.startswith("refund."):
            intent = self.client.v1.refunds.retrieve(object_id).payment_intent
        elif event_type.startswith("charge.dispute."):
            intent = self.client.v1.disputes.retrieve(object_id).payment_intent
        else:
            return None
        if not intent:
            return None
        found = self.client.v1.checkout.sessions.list({"payment_intent": intent, "limit": 1})
        return found.data[0].id if found.data else None

    def list_refunds(self, intent):
        page = self.client.v1.refunds.list({"payment_intent": intent, "limit": 100})
        return [RefundInfo(r.id, r.amount, r.status) for r in page.auto_paging_iter()]

    def list_disputes(self, intent):
        page = self.client.v1.disputes.list({"payment_intent": intent, "limit": 100})
        return [DisputeInfo(d.id, d.status) for d in page.auto_paging_iter()]

    def recent_refunds(self, since):
        """since以降に始まった返金を (payment_intent, RefundInfo) で、すべて順に返す。"""
        page = self.client.v1.refunds.list({"created": {"gte": int(since.timestamp())}, "limit": 100})
        for r in page.auto_paging_iter():
            yield r.payment_intent, RefundInfo(r.id, r.amount, r.status)

    def recent_disputes(self, since):
        page = self.client.v1.disputes.list({"created": {"gte": int(since.timestamp())}, "limit": 100})
        for d in page.auto_paging_iter():
            yield d.payment_intent, DisputeInfo(d.id, d.status)

    @staticmethod
    def dashboard_url(payment):
        """運営者が返金するためのStripeの画面。"""
        if not payment.payment_intent_id:
            return None
        mode = "" if payment.livemode else "test/"
        return f"https://dashboard.stripe.com/{mode}payments/{payment.payment_intent_id}"

    @staticmethod
    def _session(s):
        return Session(
            id=s.id,
            status=s.status,
            payment_status=s.payment_status,
            amount_total=s.amount_total,
            currency=(s.currency or "").upper(),
            order_number=s.client_reference_id,
            payment_intent_id=s.payment_intent,
            livemode=s.livemode,
            url=s.url,
        )


def get_gateway():
    return import_string(settings.PAYMENT_GATEWAY)()
