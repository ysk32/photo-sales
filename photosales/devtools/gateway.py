"""手元用の模擬の決済。DEBUGの時だけ選ばれる。実際の請求は起きない。"""

import uuid

from photosales.payment.gateway import DisputeInfo, RefundInfo, Session

from .models import DevSession


class DevGateway:
    def create_session(self, payment, *, success_url, cancel_url, expires_at):
        order = payment.order
        row = DevSession.objects.create(
            id=f"cs_dev_{uuid.uuid4().hex}", success_url=success_url, cancel_url=cancel_url,
            data={
                "status": "open", "payment_status": "unpaid", "amount_total": order.total, "currency": "JPY",
                "order_number": order.number, "payment_intent_id": None, "livemode": False,
            },
        )
        return self._session(row)

    def retrieve_session(self, session_id):
        return self._session(DevSession.objects.get(pk=session_id))

    def expire_session(self, session_id):
        row = DevSession.objects.get(pk=session_id)
        if row.data["status"] == "open":
            row.data["status"] = "expired"
            row.save()
        return self._session(row)

    def session_id_for(self, event_type, object_id):
        if event_type.startswith("checkout.session."):
            return object_id
        for row in DevSession.objects.all():
            if any(x["id"] == object_id for x in row.refunds + row.disputes):
                return row.pk
        return None

    def list_refunds(self, intent):
        return [RefundInfo(**r) for r in self._by_intent(intent).refunds]

    def list_disputes(self, intent):
        return [DisputeInfo(**d) for d in self._by_intent(intent).disputes]

    def recent_refunds(self, since):  # 模擬の返金は日時を持たないので、すべて返す
        for row in DevSession.objects.exclude(refunds=[]):
            for r in row.refunds:
                yield row.data["payment_intent_id"], RefundInfo(**r)

    def recent_disputes(self, since):
        for row in DevSession.objects.exclude(disputes=[]):
            for d in row.disputes:
                yield row.data["payment_intent_id"], DisputeInfo(**d)

    @staticmethod
    def dashboard_url(payment):
        return None

    # --- 模擬の画面と試験から呼ぶ操作 ---
    @staticmethod
    def pay(session_id, **over):
        row = DevSession.objects.get(pk=session_id)
        row.data |= {
            "status": "complete", "payment_status": "paid", "payment_intent_id": f"pi_{row.pk[7:]}"
        } | over
        row.save()

    @staticmethod
    def refund(session_id, amount, status="succeeded"):
        row = DevSession.objects.get(pk=session_id)
        row.refunds.append({"id": f"re_{uuid.uuid4().hex[:16]}", "amount": amount, "status": status})
        row.save()
        return row.refunds[-1]["id"]

    @staticmethod
    def dispute(session_id, status="needs_response"):
        row = DevSession.objects.get(pk=session_id)
        row.disputes.append({"id": f"dp_{uuid.uuid4().hex[:16]}", "status": status})
        row.save()
        return row.disputes[-1]["id"]

    @staticmethod
    def _by_intent(intent):
        return DevSession.objects.get(data__payment_intent_id=intent)

    @staticmethod
    def _session(row):
        return Session(id=row.pk, url=f"/dev/checkout/{row.pk}/", **row.data)
