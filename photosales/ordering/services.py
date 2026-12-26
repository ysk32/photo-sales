import secrets

from django.utils import timezone

from .models import EmailMessage, Order

NUMBER_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def new_order_number():
    """日付＋乱数。連番にしない。"""
    while True:
        tail = "".join(secrets.choice(NUMBER_ALPHABET) for _ in range(6))
        number = f"{timezone.localdate():%Y%m%d}-{tail}"
        if not Order.objects.filter(number=number).exists():
            return number


def queue_email(order, kind, *, to_email=None):
    """メールの行と送信ジョブを、呼び出し元のトランザクションの中で登録する。"""
    from .tasks import send_email

    message = EmailMessage.objects.create(
        order=order, kind=kind, to_email=to_email or (order.buyer_email if order else None)
    )
    send_email.defer(message_id=message.pk)
    return message


def mask_email(address):
    """画面に出すメールアドレス。ta•••@example.com の形。"""
    name, _, domain = (address or "").partition("@")
    return f"{name[:2]}•••@{domain}" if domain else ""


def active_items_with_photo(photo, *, statuses=("pending", "paid", "refund_pending")):
    """この写真を含む、終わっていない注文。"""
    return Order.objects.filter(items__photo=photo, payment_status__in=statuses)
