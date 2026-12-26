import secrets

from django.db import transaction
from django.utils import timezone

from photosales.core.locks import advisory_lock
from photosales.core.models import SiteSettings

from .models import EmailMessage, Order

NUMBER_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def new_order_number():
    """日付＋乱数。連番にしない。"""
    while True:
        tail = "".join(secrets.choice(NUMBER_ALPHABET) for _ in range(6))
        number = f"{timezone.localdate():%Y%m%d}-{tail}"
        if not Order.objects.filter(number=number).exists():
            return number


# 失敗のうち、わざと送らなかったもの。画面にもこのまま出す
NOT_SENT = "送りませんでした: "
ADDRESS_CHANGED = NOT_SENT + "注文の宛先が、このメールの後で変わりました"
REPLACED = NOT_SENT + "新しいリンクのメールに置き換えました"


def stop_unsent_emails(order, *, address_changed=False):
    """まだ送っていないメールを止める。リンクの再送（と宛先の訂正）の時に呼ぶ。"""
    rows = order.emails.filter(status__in=["queued", "failed"])
    if not address_changed:
        rows = rows.filter(kind__in=["order_paid", "link_resent"])
    rows.update(
        status="failed", last_error=ADDRESS_CHANGED if address_changed else REPLACED, updated_at=timezone.now()
    )


def queue_email(order, kind, *, to_email=None):
    """メールの行と送信ジョブを、呼び出し元のトランザクションの中で登録する。"""
    from .tasks import send_email

    message = EmailMessage.objects.create(
        order=order, kind=kind, to_email=to_email or (order.buyer_email if order else None)
    )
    send_email.defer(message_id=message.pk)
    return message


OPERATOR_ALERT_DELAY = {"minutes": 3}


@transaction.atomic
def queue_operator_alert():
    """運営者への通知（M04）を登録する。件数は送る時に数える。

    少し待ってから送り、その間に起きたことは1通にまとめる。
    """
    from .tasks import send_email

    address = SiteSettings.load().email
    if not address:
        return None
    advisory_lock("operator_alert")
    # 送り始めた通知（attempts > 0）は件数を数え終えているかもしれないので、当てにしない。
    # 行をロックして、数えるのをこの変更の確定まで待たせる
    waiting = EmailMessage.objects.select_for_update().filter(
        kind="operator_alert", status="queued", attempts=0
    ).first()
    if waiting:
        return waiting
    message = EmailMessage.objects.create(order=None, kind="operator_alert", to_email=address)
    send_email.configure(schedule_in=OPERATOR_ALERT_DELAY).defer(message_id=message.pk)
    return message


def mask_email(address):
    """画面に出すメールアドレス。ta•••@example.com の形。"""
    name, _, domain = (address or "").partition("@")
    return f"{name[:2]}•••@{domain}" if domain else ""


def active_items_with_photo(photo, *, statuses=("pending", "paid", "refund_pending")):
    """この写真を含む、終わっていない注文。"""
    return Order.objects.filter(items__photo=photo, payment_status__in=statuses)
