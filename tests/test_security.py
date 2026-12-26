"""守り。設定、二要素、メールの宛先、ログ、同時に来た要求、壊れた通知。"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

import pytest
import stripe
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import (
    TOTP,
    generate_totp_secret,
    hotp_value,
    yield_hotp_counters_from_time,
)
from django.conf import settings
from django.contrib.sessions.backends.base import UpdateError
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.urls import reverse

from photosales import workflows as w
from photosales.access import services as access
from photosales.access.models import AccessAttempt
from photosales.accounts.mfa import SESSION_KEY, TIME_KEY
from photosales.catalog.models import DeletionRequest
from photosales.core import sessions
from photosales.ordering.models import EmailMessage, Order, OrderLink
from photosales.ordering.tasks import send_email
from photosales.payment.models import WebhookEvent

pytestmark = pytest.mark.django_db
PASSWORD = "demo-password-123"


@pytest.fixture(autouse=True)
def clean_cache(db):
    cache.clear()


@pytest.fixture
def album(shop):
    return shop.album(shop.event())


def run_together(*jobs):
    """別々のスレッドで同時に動かし、結果を返す。"""
    results, ready = [], threading.Barrier(len(jobs))

    def go(job):
        try:
            ready.wait()
            results.append(job())
        except Exception as exc:
            results.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=go, args=(job,)) for job in jobs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return results


# --- 設定 ---

PRODUCTION = {
    "PS_SECRET_KEY": "a" * 32, "PS_ACCESS_CODE_KEY": "b" * 32, "PS_MFA_KEY": "c" * 32, "PS_ALLOWED_HOSTS": "photo.example.com",
    "PS_SITE_URL": "https://photo.example.com", "PS_DB_PASSWORD": "d", "PS_S3_ENDPOINT": "https://s3.example.com",
    "PS_S3_ACCESS_KEY": "e", "PS_S3_SECRET_KEY": "f", "PS_STRIPE_API_KEY": "sk_test_x",
    "PS_STRIPE_WEBHOOK_SECRET": "whsec_x", "PS_SMTP_HOST": "smtp.example.com", "PS_FROM_EMAIL": "a@example.com",
}


def load_settings(**env):
    code = (
        "from config import settings as s; import json;"
        "print(json.dumps([s.DEBUG, s.PAYMENT_GATEWAY, s.ALLOWED_HOSTS, 'photosales.devtools' in s.INSTALLED_APPS]))"
    )
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PS_")}
    return subprocess.run(
        [sys.executable, "-c", code], cwd=settings.BASE_DIR, env=clean | env, capture_output=True, text=True
    )


def test_forgotten_debug_flag_does_not_start_as_development():
    result = load_settings()
    assert result.returncode and "ImproperlyConfigured" in result.stderr
    assert all(name in result.stderr for name in PRODUCTION)


@pytest.mark.parametrize("name", PRODUCTION)
def test_each_missing_value_is_named(name):
    result = load_settings(**{k: v for k, v in PRODUCTION.items() if k != name})
    line = result.stderr.strip().splitlines()[-1]
    assert result.returncode and name in line and not any(n in line for n in PRODUCTION if n != name)


def test_production_and_development_settings():
    assert json.loads(load_settings(**PRODUCTION).stdout) == [
        False, "photosales.payment.gateway.StripeGateway", ["photo.example.com"], False,
    ]
    assert json.loads(load_settings(PS_DEBUG="1").stdout)[0] is True


# --- 二要素 ---

def totp_code(secret):
    if time.time() % 30 > 27:  # 送るまでの間に、コードが切り替わらないようにする
        time.sleep(3.1)
    return f"{hotp_value(secret, next(yield_hotp_counters_from_time())):06}"


def enroll(user):
    secret = generate_totp_secret()
    RecoveryCodes.activate(user)
    return secret, TOTP.activate(user, secret).instance


def reauthenticate(client):
    return client.post(reverse("account_reauthenticate"), {"password": PASSWORD, "next": reverse("mfa_index")})


MFA_PAGES = [
    "mfa_deactivate_totp", "mfa_activate_totp", "mfa_view_recovery_codes", "mfa_generate_recovery_codes",
    "mfa_download_recovery_codes", "account_change_password",
]


def test_password_only_login_cannot_replace_totp(client, operator):
    """登録より前に作ったログインは、登録と同時に切れる。残っていても付け替えられない。"""
    client.force_login(operator)
    enroll(operator)
    assert client.get(reverse("mfa_deactivate_totp")).url.startswith(reverse("account_login"))

    client.force_login(operator)  # パスワードだけで通った状態
    reauthenticate(client)
    totp = Authenticator.objects.get(user=operator, type="totp").pk
    for name in MFA_PAGES:
        for method in (client.get, client.post):
            assert method(reverse(name)).url.startswith(reverse("mfa_reauthenticate")), name
    assert Authenticator.objects.filter(pk=totp).exists()


def test_replacing_totp_ends_other_logins(operator):
    secret, totp = enroll(operator)
    mine, other = Client(), Client()
    for c in (mine, other):
        c.force_login(operator)
        session = c.session
        session[SESSION_KEY], session[TIME_KEY] = totp.pk, int(time.time())
        session.save()
        assert c.get(reverse("admin:index")).status_code == 200
    mine.post(reverse("mfa_reauthenticate"), {"code": totp_code(secret), "next": reverse("mfa_index")})
    assert mine.post(reverse("mfa_deactivate_totp")).url == reverse("mfa_activate_totp")
    assert reverse("account_login") in other.get(reverse("mfa_index")).url

    late = Client()  # 外している間に、パスワードだけでログインした人
    late.force_login(operator)
    mine.get(reverse("mfa_activate_totp"))
    mine.post(reverse("mfa_activate_totp"), {"code": totp_code(mine.session["mfa.totp.secret"])})
    assert mine.get(reverse("admin:index")).status_code == 200
    assert reverse("account_login") in late.get(reverse("mfa_index")).url


# --- メールの宛先 ---

def test_old_mail_is_not_sent_after_address_correction(shop, album, client):
    order = shop.order(client, album)
    old = order.emails.get(kind="order_paid")
    new = w.resend_link(order, new_email="new@example.com")
    old.refresh_from_db()
    assert old.status == "failed" and "送りませんでした" in old.last_error
    links = OrderLink.objects.count()
    send_email(old.pk)  # 待っていたジョブ
    EmailMessage.objects.filter(pk=old.pk).update(status="queued")  # 運営者の「やり直す」
    send_email(old.pk)
    old.refresh_from_db()
    assert old.status == "failed" and "宛先" in old.last_error
    assert not mail.outbox and OrderLink.objects.count() == links
    send_email(new.pk)
    assert [m.to for m in mail.outbox] == [["new@example.com"]]


def test_resend_without_correction_stops_the_unsent_mail(shop, album, client):
    order = shop.order(client, album)
    w.resend_link(order)
    for message in order.emails.order_by("pk"):
        send_email(message.pk)
    assert len(mail.outbox) == 1 and "使えなくなりました" in mail.outbox[0].body


def test_failed_mail_can_be_retried(shop, album, client, monkeypatch):
    message = shop.order(client, album).emails.get()
    with monkeypatch.context() as m:
        m.setattr("photosales.ordering.tasks.send_mail", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            send_email(message.pk)
    message.refresh_from_db()
    assert (message.status, message.last_error) == ("failed", "ZeroDivisionError")
    send_email(message.pk)
    message.refresh_from_db()
    assert (message.status, message.last_error, message.attempts) == ("sent", None, 2) and len(mail.outbox) == 1


# --- 運営者への通知 ---

def test_deletion_request_alerts_once(shop, album):
    photo = album.photos.first()
    first = w.receive_deletion_request(photo, reason="秘密の理由", contact="parent@example.com")
    assert w.receive_deletion_request(photo, reason="秘密の理由", contact="parent@example.com") == first
    w.receive_deletion_request(photo, reason="", contact="")
    assert DeletionRequest.objects.count() == 2 and DeletionRequest.objects.get(reason="").contact is None
    alert = EmailMessage.objects.get(kind="operator_alert")
    send_email(alert.pk)
    text = mail.outbox[0].subject + mail.outbox[0].body
    assert "2件" in mail.outbox[0].subject and "依頼: 2件" in text
    assert "秘密" not in text and "parent" not in text
    w.receive_deletion_request(photo, reason="別", contact="")
    assert EmailMessage.objects.filter(kind="operator_alert").count() == 2


def test_no_alert_without_address(shop, site, album):
    site.email = ""
    site.save()
    assert w.receive_deletion_request(album.photos.first(), reason="", contact="").status == "received"
    assert not EmailMessage.objects.exists()


# --- ログ ---

def test_order_link_token_is_hidden_in_logs(client):
    token = "sS-secret_token123"
    lines = []
    record = logging.LogRecord("django.server", 20, "", 0, '"%s" %s %s', (f"GET /o/{token} HTTP/1.1", "302", "0"), None)
    for name in settings.LOGGING["handlers"]:
        handler = logging.getHandlerByName(name)
        assert handler.filter(record), name
        lines.append(handler.format(record))
    assert all("/o/***" in line and "secret" not in line and "HTTP/1.1" in line for line in lines)
    # 使えないリンクの404の警告
    warning = logging.LogRecord("django.request", 30, "", 0, "%s: %s", ("Not Found", f"/o/{token}"), None)
    root = logging.getHandlerByName("console")
    root.filter(warning)
    assert token not in root.format(warning)


# --- 同時に来た要求 ---

@pytest.mark.django_db(transaction=True)
def test_four_tabs_leave_one_payable_order(shop, album, client, monkeypatch):
    shop.enter(client, album)
    session = client.session
    session["carts"] = {str(album.event_id): [str(p.pk) for p in album.photos.all()[:2]]}
    session.save()
    url = reverse("confirm", args=[album.event_id])
    gateway = type(w.get_gateway())
    create = gateway.create_session

    def slow(*args, **kwargs):
        time.sleep(0.1)
        return create(*args, **kwargs)

    monkeypatch.setattr(gateway, "create_session", slow)
    forms = []
    for _ in range(4):
        page = client.get(url).content.decode()
        forms.append(
            dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page))
            | {"email": "buyer@example.com", "email2": "buyer@example.com"}
        )
    assert len({f["form_token"] for f in forms}) == 4

    def submit(form):
        tab = Client()
        tab.cookies = client.cookies.copy()
        return tab.post(url, form).status_code

    results = run_together(*[lambda f=f: submit(f) for f in forms])
    assert results == [302] * 4
    assert Order.objects.filter(payment_status="pending").count() == 1
    # 後から保存したタブに、注文の控えと見る権限を消されていない
    order = Order.objects.get(payment_status="pending")
    assert client.session[w.OPEN_ORDER_KEY] == {str(album.event_id): order.pk}
    assert client.get(reverse("checkout_return") + f"?order={order.number}").status_code == 200
    assert len(client.session["orders"]) == Order.objects.count()


def test_no_row_lock_during_payment_gateway_call(shop, album, client, monkeypatch):
    held = []
    gateway = type(w.get_gateway())
    create = gateway.create_session

    def spy(self, payment, **kwargs):
        with connection.cursor() as c:
            c.execute("select count(*) from pg_locks where locktype = 'advisory' and granted and pid = pg_backend_pid()")
            held.append(c.fetchone()[0])
        return create(self, payment, **kwargs)

    monkeypatch.setattr(gateway, "create_session", spy)
    shop.order(client, album, paid=False)
    with connection.cursor() as c:
        c.execute("select count(*) from pg_locks where locktype = 'advisory' and pid = pg_backend_pid()")
        assert (held, c.fetchone()[0]) == ([1], 0)


@pytest.mark.parametrize(("base", "mine", "theirs", "merged"), [
    ({"a": 1}, {"a": 1, "b": 2}, {"a": 3}, {"a": 3, "b": 2}),
    ({"a": 1, "b": 2}, {"b": 2}, {"a": 1, "b": 3}, {"b": 3}),
    ({"o": {"x": 1}}, {"o": {"x": 1, "y": 2}}, {"o": {"x": 1, "z": 3}}, {"o": {"x": 1, "y": 2, "z": 3}}),
    ({"c": [1, 2]}, {"c": [2, 3]}, {"c": [1, 2, 4]}, {"c": [2, 4, 3]}),
    ({"a": 1}, {"a": 2}, {"a": 3}, {"a": 2}),
    ({"a": 1}, {"a": 2}, {}, {"a": 2}),
])
def test_session_merge(base, mine, theirs, merged):
    assert sessions.merge(base, mine, theirs) == merged


def test_sessions_saved_together_keep_both_changes(client):
    first = client.session
    first["carts"] = {"e": ["1"]}
    first.save()
    a, b = (sessions.SessionStore(first.session_key) for _ in range(2))
    a["carts"], b["carts"] = {"e": ["1", "2"]}, {"e": ["1", "3"]}
    a.save()
    b.save()
    assert sessions.SessionStore(first.session_key)["carts"] == {"e": ["1", "2", "3"]}
    a.flush()
    b["x"] = 1
    with pytest.raises(UpdateError):  # ログアウトしたセッションは生き返らない
        b.save()


@pytest.mark.django_db(transaction=True)
def test_attempt_limit_holds_for_simultaneous_requests(site):
    def attempt():
        wait = access.attempt_wait_seconds("192.0.2.1", "device")
        if not wait:
            time.sleep(0.05)
            access.record_attempt("192.0.2.1", "device", False)
        return wait

    results = run_together(*[attempt] * 20)
    assert results.count(0) == 5 and AccessAttempt.objects.count() == 5


def test_successful_attempt_does_not_count_as_failure(site):
    for _ in range(8):
        assert access.attempt_wait_seconds("192.0.2.1", "device") == 0
        access.record_attempt("192.0.2.1", "device", True)
    assert AccessAttempt.objects.filter(succeeded=True).count() == 8


# --- 壊れた通知 ---

def send_webhook(client, body):
    body = body if isinstance(body, str) else json.dumps(body)
    now = int(time.time())
    sign = stripe.WebhookSignature._compute_signature(f"{now}.{body}", settings.STRIPE_WEBHOOK_SECRET)
    return client.post(
        reverse("stripe_webhook"), body, content_type="application/json", headers={"stripe-signature": f"t={now},v1={sign}"}
    ).status_code


EVENT = {
    "id": "evt_1", "type": "checkout.session.completed", "livemode": False, "data": {"object": {"id": "cs_1"}},
}


@pytest.mark.parametrize("body", [
    [], {}, "x", "null", '"a"', "1",
    *({k: v for k, v in EVENT.items() if k != missing} for missing in EVENT),
    EVENT | {"data": {}}, EVENT | {"data": []}, EVENT | {"data": {"object": "cs_1"}}, EVENT | {"id": 1},
    EVENT | {"id": "e" * 256}, EVENT | {"type": ["x"]}, EVENT | {"livemode": "no"},
    EVENT | {"data": {"object": {"id": None}}},
])
def test_signed_but_broken_webhook_is_400(client, body):
    assert send_webhook(client, body) == 400
    assert not WebhookEvent.objects.exists()


def test_good_webhooks_are_accepted(client):
    assert send_webhook(client, EVENT) == send_webhook(client, EVENT) == 200
    assert WebhookEvent.objects.count() == 1
    assert send_webhook(client, EVENT | {"id": "evt_2", "type": "customer.created", "data": {}}) == 200
    assert WebhookEvent.objects.count() == 1
