"""公開前の点検（2026-12-26）で見つけた問題が、戻らないことを確かめる。"""

import time
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from photosales import retention
from photosales import workflows as w
from photosales.accounts import mfa
from photosales.core import net, storage
from photosales.ordering.models import Order
from photosales.payment.gateway import StripeGateway

from .test_security import PRODUCTION, enroll, load_settings, totp_code


@pytest.fixture
def album(shop):
    return shop.album(shop.event())


# --- 二重払い ---

@pytest.mark.django_db
def test_no_new_order_while_the_old_checkout_is_still_payable(shop, album, client, monkeypatch):
    """前の支払い画面を閉じられなかった時に、もう1つ支払える注文を作らない。"""
    shop.order(client, album, paid=False)
    gateway = type(w.get_gateway())
    monkeypatch.setattr(gateway, "expire_session", lambda self, sid: self.retrieve_session(sid))
    with pytest.raises(w.CheckoutUnavailable):
        shop.order(client, album, paid=False)
    assert Order.objects.count() == 1


# --- Stripeの明細の上限 ---

def stripe_lines(count):
    """count枚の注文で、Stripeへ送る明細。"""
    sent = {}
    items = [
        SimpleNamespace(quantity=1, unit_price=330, product_name="ダウンロード版", tag=f"{n:04}") for n in range(count)
    ]
    order = SimpleNamespace(number="20261226-ABCDEF", buyer_email="b@example.com", items=SimpleNamespace(all=lambda: items))

    def create(params, options):
        sent.update(params)
        return SimpleNamespace(
            id="cs_1", status="open", payment_status="unpaid", amount_total=330 * count, currency="jpy",
            client_reference_id=order.number, payment_intent=None, livemode=False, url="https://checkout.stripe.com/x",
        )

    gateway = StripeGateway.__new__(StripeGateway)
    gateway.client = SimpleNamespace(
        v1=SimpleNamespace(checkout=SimpleNamespace(sessions=SimpleNamespace(create=create)))
    )
    gateway.create_session(
        SimpleNamespace(order=order, idempotency_key="k"), success_url="s", cancel_url="c", expires_at=timezone.now()
    )
    return sent["line_items"]


@pytest.mark.parametrize(("count", "lines"), [(1, 1), (100, 100), (101, 1), (450, 1)])
def test_large_orders_fit_in_one_checkout(count, lines):
    """Stripeの明細は100行まで。超える時はまとめ、合計は変えない。"""
    rows = stripe_lines(count)
    assert len(rows) == lines
    assert sum(r["quantity"] * r["price_data"]["unit_amount"] for r in rows) == 330 * count


# --- コードの試行の制限 ---

def rate_key(address):
    return net.rate_limit_ip(RequestFactory().get("/", REMOTE_ADDR=address))


def test_ipv6_addresses_of_one_line_share_the_limit():
    """IPv6は1つの回線に2の64乗個のIPがある。IPを変えて制限を逃れ、全体の制限を使い切れないようにする。"""
    assert rate_key("2001:db8:1:2::1") == rate_key("2001:db8:1:2:ffff::9") != rate_key("2001:db8:1:3::1")
    assert rate_key("192.0.2.1") == rate_key("::ffff:192.0.2.1") != rate_key("::ffff:192.0.2.2")


@pytest.mark.django_db
def test_changing_ipv6_address_does_not_reset_the_wait(site):
    codes = [
        Client(REMOTE_ADDR=f"2001:db8:1:2::{n:x}").post(reverse("code_entry"), {"code": "AAAAA-AAAAA"}).status_code
        for n in range(1, 42)
    ]
    assert codes == [200] * 40 + [429]


# --- 運営者のログインの長さ ---

@pytest.mark.django_db
def test_operator_must_pass_mfa_again_after_twelve_hours(client, operator):
    cache.clear()
    secret, totp = enroll(operator)
    client.force_login(operator)

    def passed_at(value):
        session = client.session
        session[mfa.SESSION_KEY], session[mfa.TIME_KEY] = totp.pk, value
        session.save()

    limit = 12 * 3600
    passed_at(int(time.time()) - limit + 60)
    assert client.get(reverse("admin:index")).status_code == 200
    for old in (int(time.time()) - limit - 1, None):
        passed_at(old)
        for page in ("admin:index", "backoffice_upload"):
            response = client.get(reverse(page), follow=True)
            assert response.redirect_chain[-1][0].startswith(reverse("mfa_reauthenticate")), page
    client.post(reverse("mfa_reauthenticate"), {"code": totp_code(secret)})
    assert client.get(reverse("admin:index")).status_code == 200


# --- 期限の切れたセッション ---

@pytest.mark.django_db
def test_expired_sessions_are_removed(client):
    """セッションには、購入者が入力したメールアドレスが残ることがある。"""
    live = client.session
    live["confirm_notice"] = {"values": {"email": "buyer@example.com"}}
    live.save()
    old = Client().session
    old.save()
    Session.objects.filter(pk=old.session_key).update(expire_date=timezone.now() - timedelta(minutes=1))
    assert retention.purge_old_records()["sessions"] == 1
    assert list(Session.objects.values_list("pk", flat=True)) == [live.session_key]


# --- 本番の設定の間違い ---

@pytest.mark.parametrize(("name", "value"), [
    ("PS_SECRET_KEY", "dev-only-secret-key"),
    ("PS_ACCESS_CODE_KEY", "short"),
    ("PS_MFA_KEY", "dev-only-mfa-key"),
    ("PS_SITE_URL", "http://photo.example.com"),
    ("PS_STRIPE_API_KEY", "sk_live_example"),
])
def test_dangerous_production_values_are_refused(name, value):
    result = load_settings(**PRODUCTION | {name: value})
    line = result.stderr.strip().splitlines()[-1]
    assert result.returncode and "ImproperlyConfigured" in line and name in line
    assert value not in line or name == "PS_SITE_URL"  # 鍵の値は出さない


def test_live_key_needs_live_mode():
    live = PRODUCTION | {"PS_STRIPE_API_KEY": "sk_live_example", "PS_STRIPE_LIVEMODE": "1"}
    assert load_settings(**live).returncode == 0
    assert load_settings(**live | {"PS_STRIPE_API_KEY": "sk_test_example"}).returncode


@pytest.mark.parametrize("style", ["path", "virtual"])
def test_csp_allows_the_host_of_signed_urls(settings, style):
    from config.settings import storage_origins

    base = "https://s3.ap-northeast-1.amazonaws.com"
    settings.S3_PUBLIC_ENDPOINT_URL = base + "/"
    settings.S3_OPTIONS = settings.S3_OPTIONS | {"addressing_style": style, "bucket_name": "photos"}
    storage._client.cache_clear()
    try:
        url = urlsplit(storage.signed_get_url("a.jpg"))
    finally:
        storage._client.cache_clear()
    assert f"{url.scheme}://{url.netloc}" in storage_origins(base + "/", "photos", style)
