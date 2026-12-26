"""運営者の画面（A01〜A04、A06、A07、A09〜A16）。"""

import re

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import (
    TOTP,
    generate_totp_secret,
    hotp_value,
    yield_hotp_counters_from_time,
)
from django.contrib import admin
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from photosales.access.models import AccessCode
from photosales.access.services import find_code
from photosales.accounts.mfa import SESSION_KEY
from photosales.accounts.models import User
from photosales.backoffice.access import operator_required
from photosales.backoffice.admin_settings import contrast_with_white
from photosales.catalog.models import DeletionRequest, Event, Photo, Product
from photosales.core.models import AuditLog, SiteSettings
from photosales.ordering.models import EmailMessage
from photosales.payment.models import WebhookEvent

pytestmark = pytest.mark.django_db
PASSWORD = "demo-password-123"
HOME = "/admin/"


@pytest.fixture(autouse=True)
def clean_cache():
    """試行の制限と、使った確認コードの記録を消す。"""
    cache.clear()


def totp_code(secret):
    return f"{hotp_value(secret, next(yield_hotp_counters_from_time())):06}"


def enroll(user):
    secret = generate_totp_secret()
    RecoveryCodes.activate(user)
    return secret, TOTP.activate(user, secret).instance


def sign_in(client, user):
    """二要素を通った状態にする（画面を通さない）。"""
    totp = Authenticator.objects.filter(user=user, type="totp").first() or enroll(user)[1]
    client.force_login(user)
    session = client.session
    session[SESSION_KEY] = totp.pk
    session.save()
    return client


@pytest.fixture
def staff(client, operator):
    return sign_in(client, operator)


def change(obj):
    return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk])


def op(obj, name):
    return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_operation", args=[obj.pk, name])


def listing(model, query=""):
    return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist") + query


def body(response):
    return response.content.decode()


def logged(action):
    return AuditLog.objects.filter(action=action, actor_type="operator")


# --- A01 ログインと二要素 ---

def login(client, password=PASSWORD, email="admin@example.com", **query):
    return client.post(reverse("account_login"), {"login": email, "password": password, **query})


def test_admin_login_goes_to_the_only_login_page(client):
    response = client.get("/admin/catalog/event/", follow=True)
    assert response.redirect_chain[-1][0].startswith("/accounts/login/?next=%2Fadmin%2Fcatalog%2Fevent%2F")


def test_first_login_must_set_up_mfa(client, operator, django_capture_on_commit_callbacks):
    assert login(client, next="/admin/ordering/order/").status_code == 302
    for url in (HOME, "/admin/ordering/order/", "/admin/upload/", "/admin/codes/issue/"):
        response = client.get(url, follow=True)
        assert any("/accounts/2fa/totp/activate/" in u for u, _ in response.redirect_chain), url
    page = client.post(reverse("account_reauthenticate"), {
        "password": PASSWORD, "next": reverse("mfa_activate_totp"),
    }, follow=True)
    assert "data:image/svg+xml;base64," in body(page)
    secret = client.session["mfa.totp.secret"]
    wrong = client.post(reverse("mfa_activate_totp"), {"code": "abcdef"})
    assert "コードが正しくありません" in body(wrong) and client.get(HOME).status_code == 302
    with django_capture_on_commit_callbacks(execute=True):
        done = client.post(reverse("mfa_activate_totp"), {"code": totp_code(secret)})
    done = client.get(done.url)
    codes = RecoveryCodes(Authenticator.objects.get(user=operator, type="recovery_codes")).get_unused_codes()
    assert len(codes) == 10 and all(c in body(done) for c in codes)
    assert client.get(HOME).status_code == 200
    assert logged("mfa_enabled").count() == 1


def test_login_with_totp_and_recovery_code(client, operator):
    secret, _ = enroll(operator)
    assert login(client).url == reverse("mfa_authenticate")
    assert client.get(HOME).status_code == 302
    assert "コードが正しくありません" in body(client.post(reverse("mfa_authenticate"), {"code": "000"}))
    client.post(reverse("mfa_authenticate"), {"code": totp_code(secret)})
    assert client.get(HOME).status_code == 200
    client.post(reverse("admin:logout"))
    assert client.get(HOME).status_code == 302

    code = RecoveryCodes(Authenticator.objects.get(user=operator, type="recovery_codes")).get_unused_codes()[0]
    login(client)
    client.post(reverse("mfa_authenticate"), {"code": code})
    assert client.get(HOME).status_code == 200


def test_session_without_mfa_is_not_enough(client, operator):
    """二要素が設定済みでも、このログインで通っていなければ開けない。"""
    enroll(operator)
    client.force_login(operator)
    assert reverse("mfa_reauthenticate") in client.get(HOME, follow=True).redirect_chain[-1][0]


def test_mfa_reset_ends_other_sessions(staff, operator):
    assert staff.get(HOME).status_code == 200
    Authenticator.objects.filter(user=operator).delete()
    enroll(operator)
    assert staff.get(HOME).status_code == 302


def test_operator_required(client, operator):
    view = operator_required(lambda request: HttpResponse("ok"))

    def ask(user, session, **kwargs):
        request = RequestFactory().get("/admin/upload/", **kwargs)
        request.user, request.session = user, session
        return view(request)

    totp = enroll(operator)[1]
    assert ask(operator, {SESSION_KEY: totp.pk}).content == b"ok"
    assert ask(operator, {}).status_code == 302
    assert ask(operator, {SESSION_KEY: totp.pk + 1}).status_code == 302
    assert ask(operator, {}, headers={"accept": "application/json"}).status_code == 403
    other = User.objects.create_user("b@example.com", PASSWORD)
    assert ask(other, {SESSION_KEY: totp.pk}).status_code == 302


def test_login_attempts_are_limited(client, operator):
    pages = [body(login(client, "wrong-password")) for _ in range(6)]
    assert "メールアドレスかパスワードが違います" in pages[0]
    assert "しばらくログインできません" in pages[-1]
    assert "しばらくログインできません" in body(login(client))


@pytest.mark.parametrize("path", [
    "signup/", "email/", "password/reset/", "password/set/", "confirm-email/", "login/code/", "2fa/totp/deactivate/",
])
def test_unused_account_pages_are_closed(staff, path):
    assert staff.get(f"/accounts/{path}").status_code == 404


def test_password_change(staff, operator):
    new = "another-long-pass-9"
    response = staff.post(reverse("account_change_password"), {
        "oldpassword": PASSWORD, "password1": new, "password2": new,
    })
    assert response.url == HOME
    operator.refresh_from_db()
    assert operator.check_password(new) and staff.get(HOME).status_code == 200


def test_recovery_codes_can_be_renewed(staff, operator, django_capture_on_commit_callbacks):
    old = RecoveryCodes(Authenticator.objects.get(user=operator, type="recovery_codes")).get_unused_codes()
    url = reverse("mfa_generate_recovery_codes")
    assert reverse("account_reauthenticate") in staff.get(url).url
    staff.post(reverse("account_reauthenticate"), {"password": PASSWORD, "next": url})
    with django_capture_on_commit_callbacks(execute=True):
        page = body(staff.post(url, follow=True))
    assert old[0] not in page and logged("recovery_codes_generated").exists()
    assert staff.get(HOME).status_code == 200


def test_open_redirect_is_refused(staff):
    assert staff.get("/admin/login/?next=https://evil.example/").url == HOME


def test_only_own_admin_pages_are_registered():
    """二要素の秘密の値などを見せる、ほかのアプリの標準の画面を出さない。"""
    assert all(type(a).__module__.startswith("photosales.") for a in admin.site._registry.values())


# --- 全画面 ---

@pytest.fixture
def world(shop, client, operator):
    """各画面に出る物を1つずつ作る。"""
    event = shop.event()
    album = shop.album(event)
    order = shop.order(client, album)
    client.logout()
    sign_in(client, operator)
    request = DeletionRequest.objects.create(photo=album.photos.first(), reason="顔が写っている", contact="p@example.com")
    WebhookEvent.objects.create(
        provider_event_id="evt_1", type="refund.created", object_id="re_1", livemode=False, status="failed",
        last_error="Timeout",
    )
    return type("World", (), {"event": event, "album": album, "order": order, "request": request, "shop": shop})


def test_every_page_opens(world, client):
    client.post(change(world.event), {})
    for model, model_admin in admin.site._registry.items():
        response = client.get(listing(model), follow=True)
        assert response.status_code == 200, model
        assert client.get(listing(model, "?q=1"), follow=True).status_code == 200, model
        for obj in model.objects.all()[:2]:
            assert client.get(change(obj)).status_code == 200, obj
            for spec in model_admin.operations():
                assert client.get(op(obj, spec["name"])).status_code in (200, 302), spec
        add = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_add")
        assert client.get(add).status_code == (200 if model_admin.can_add else 403), model
    assert client.get("/admin/ordering/").status_code == 200


def test_every_page_needs_mfa(world, client, operator):
    client.logout()
    client.force_login(operator)
    for model, model_admin in admin.site._registry.items():
        assert client.get(listing(model)).status_code == 302
        obj = model.objects.first()
        for spec in model_admin.operations():
            assert client.post(op(obj, spec["name"])).status_code == 302
    world.order.refresh_from_db()
    assert not world.order.manual_hold and not logged("order_link_resent").exists()


def test_operations_need_csrf(world, operator):
    from django.test import Client

    client = sign_in(Client(enforce_csrf_checks=True), operator)
    assert client.post(op(world.event, "close")).status_code == 403


def test_standard_delete_is_closed(world, client):
    for obj in (world.album.photos.first(), world.order, world.event, SiteSettings.load(), AuditLog.objects.first()):
        name = f"admin:{obj._meta.app_label}_{obj._meta.model_name}_delete"
        assert client.post(reverse(name, args=[obj.pk]), {"post": "yes"}).status_code == 403
    assert "delete_selected\"" not in body(client.get(listing(Photo)))


# --- A02 ---

def test_dashboard_counts_link_to_filtered_lists(world, client):
    world.order.attention_reason = "dispute"
    world.order.save()
    page = body(client.get(HOME))
    assert "対応することはありません" not in page
    for text in ("注文: 異議申立てを受けた", "写真の削除・非公開の依頼", "処理に失敗したStripeからの通知"):
        assert text in page
    urls = [u.replace("&amp;", "&") for u in re.findall(r'<a href="([^"]+)"><span class="todo-count"', page)]
    for url in urls:
        response = client.get(url)
        assert response.status_code == 200 and response.context["cl"].result_count == 1, url


def test_dashboard_says_when_nothing_is_waiting(staff, site):
    assert "対応することはありません" in body(staff.get(HOME))


# --- A03 ---

def test_blockers_are_listed_with_fixes(staff, shop, site):
    site.terms_text = ""
    site.save()
    event = shop.event(status="draft")
    Event.objects.filter(pk=event.pk).update(sales_end_at=timezone.now())
    shop.product.is_active = False
    shop.product.save()
    response = staff.get(change(event))
    blockers = response.context["blockers"]
    assert len(blockers) == 4 and all(b["fix"] and b["fix"][1] for b in blockers)
    assert "利用規約" in body(response)
    after = staff.post(op(event, "publish"), follow=True)
    event.refresh_from_db()
    assert event.status == "draft" and "公開中の写真がありません" in body(after)
    assert not logged("event_status_changed").exists()


def test_event_status_changes_only_by_operations(staff, shop):
    event = shop.event(status="draft")
    shop.album(event)
    staff.post(op(event, "publish"))
    event.refresh_from_db()
    assert event.status == "published"
    assert "すぐ" not in body(staff.get(op(event, "close")))
    event.refresh_from_db()
    assert event.status == "published"  # 確認画面を開いただけでは変わらない
    staff.post(op(event, "close"))
    event.refresh_from_db()
    assert event.status == "closed"
    assert [r.detail for r in logged("event_status_changed").order_by("pk")] == [
        {"before": "draft", "after": "published"}, {"before": "published", "after": "closed"},
    ]


def test_event_can_be_created_with_albums(staff, shop):
    response = staff.post(reverse("admin:catalog_event_add"), {
        "name": "音楽会", "price_list": shop.prices.pk, "status": "published",
        "sales_end_at_0": "2030-01-10", "sales_end_at_1": "23:59", "purge_after_0": "2030-03-10", "purge_after_1": "00:00",
        "albums-TOTAL_FORMS": 1, "albums-INITIAL_FORMS": 0, "albums-0-name": "1組", "albums-0-sort_order": 0,
    })
    assert response.status_code == 302, response.context["errors"]
    event = Event.objects.get(name="音楽会")
    assert event.status == "draft" and event.albums.get().name == "1組"
    assert logged("event_added").exists()


# --- A06 ---

def test_photo_operations(world, client):
    photo = world.album.photos.last()
    client.post(op(photo, "requeue"))  # 公開中は再処理できない
    photo.refresh_from_db()
    assert photo.processing_status == "ready"
    client.post(op(photo, "hide"))
    client.post(op(photo, "requeue"))
    photo.refresh_from_db()
    assert (photo.visibility, photo.processing_status) == ("hidden", "queued")
    assert logged("photo_hidden").count() == logged("photo_requeued").count() == 1


def test_photo_delete_warns_about_paid_orders(world, client):
    photo = world.order.items.first().photo
    page = body(client.get(op(photo, "delete_photo")))
    assert "元に戻せません" in page and "購入済みの注文は1件" in page
    client.post(op(photo, "delete_photo"))
    photo.refresh_from_db()
    world.order.refresh_from_db()
    assert photo.visibility == "deleted" and world.order.attention_reason == "photo_deleted"
    assert photo.tag not in re.findall(r'class="tag">(\d+)', body(client.get(listing(Photo))))


def test_bulk_photo_actions(world, client):
    ids = [str(p.pk) for p in world.album.photos.all()]
    act = {"_selected_action": ids, "index": 0}
    client.post(listing(Photo), {**act, "action": "hide_selected"})
    assert not world.album.photos.filter(visibility="visible").exists()
    client.post(listing(Photo), {**act, "action": "publish_selected"})
    assert world.album.photos.filter(visibility="visible").count() == 3
    page = client.post(listing(Photo), {**act, "action": "delete_selected_photos"})
    assert "3枚を削除する" in body(page) and not world.album.photos.filter(visibility="deleted").exists()
    client.post(listing(Photo), {**act, "action": "delete_selected_photos", "confirmed": 1})
    assert world.album.photos.filter(visibility="deleted").count() == 3
    assert logged("photo_deleted").count() == 3


def test_original_is_recorded(world, client):
    photo = world.album.photos.first()
    response = client.post(op(photo, "original"))
    assert response.status_code == 303 and photo.original_key in response.url
    row = logged("photo_original_viewed").get()
    assert row.target_id == str(photo.pk) and row.detail == {}


def test_photo_search_by_number(world, client):
    assert client.get(listing(Photo, "?q=0002 3")).context["cl"].result_count == 2
    assert client.get(listing(Photo, "?q=abc")).context["cl"].result_count == 0


# --- A07 ---

def test_reissued_code_is_shown_only_once(world, client):
    code = AccessCode.objects.first()
    response = client.post(op(code, "reissue"))
    code.refresh_from_db()
    plain = re.search(r"<strong>(\w{5}-\w{5})</strong>", body(response))[1]
    assert find_code(plain)[0] == code.replaced_by and code.revoked_at
    assert "no-store" in response["Cache-Control"]
    raw = plain.replace("-", "")
    pages = [client.get(u) for u in (HOME, change(code), change(code.replaced_by), listing(AccessCode), listing(AuditLog))]
    pages.append(client.post(op(code, "reissue"), follow=True))  # もう一度送っても、別のコードは作らない
    assert not any(plain in body(p) or raw in body(p) for p in pages)
    assert AccessCode.objects.filter(replaces=code).count() <= 1 and AccessCode.objects.count() == 2
    kept = str(dict(client.session.items())) + str(list(AuditLog.objects.values_list("detail", flat=True)))
    assert plain not in kept and raw not in kept


def test_code_can_be_revoked(world, client):
    code = AccessCode.objects.first()
    client.post(op(code, "revoke"))
    code.refresh_from_db()
    assert code.revoked_at and logged("access_code_revoked").exists()


# --- A09 ---

def test_product_swap_keeps_one_active(staff, shop):
    second = Product.objects.create(price_list=shop.prices, price=500, is_active=False, name="高画質")

    def save(first_active, second_active):
        data = {"name": "標準", "products-TOTAL_FORMS": 2, "products-INITIAL_FORMS": 2}
        for i, (p, on) in enumerate([(shop.product, first_active), (second, second_active)]):
            data |= {f"products-{i}-id": p.pk, f"products-{i}-price_list": shop.prices.pk,
                     f"products-{i}-name": p.name, f"products-{i}-price": p.price}
            if on:
                data[f"products-{i}-is_active"] = "on"
        return staff.post(change(shop.prices), data)

    def active():
        return list(shop.prices.products.filter(is_active=True))

    assert save(True, True).status_code == 200 and active() == [shop.product]
    assert save(False, True).status_code == 302 and active() == [second]
    assert save(True, False).status_code == 302 and active() == [shop.product]
    assert save(True, False).status_code == 302 and active() == [shop.product]


# --- A11 ---

def test_order_search(world, client):
    for q in (world.order.number, "buyer@example.com"):
        assert client.get(listing(type(world.order), f"?q={q}")).context["cl"].result_count == 1


def test_order_is_read_only_and_has_no_refund_button(world, client):
    page = body(client.get(change(world.order)))
    assert "返金は、このシステムではなくStripeの画面で" in page and 'name="_save"' not in page
    assert client.post(change(world.order), {"total": 1}).status_code == 403


def test_resend_with_corrected_address(world, client):
    order = world.order
    link = order.links.create(token_hash=b"x")
    bad = client.post(op(order, "resend"), {"new_email": "bad"})
    assert bad.status_code == 422 and not order.emails.filter(kind="link_resent").exists()
    client.post(op(order, "resend"), {"new_email": "right@example.com"})
    order.refresh_from_db()
    link.refresh_from_db()
    assert order.buyer_email == "right@example.com" and link.revoked_at
    assert order.emails.get(kind="link_resent").to_email == "right@example.com"
    assert logged("order_email_corrected").exists() and logged("order_link_resent").exists()
    assert "example.com" not in str(list(AuditLog.objects.values_list("detail", flat=True)))


def test_order_hold_extend_and_resolve(world, client):
    order = world.order
    order.attention_reason = "partial_refund"
    order.save()
    client.post(op(order, "hold"))
    order.refresh_from_db()
    assert order.fulfillment_status == "suspended"
    client.post(op(order, "release"))
    client.post(op(order, "extend"), {"days": 90, "reset_count": "on"})
    client.post(op(order, "resolve"))
    order.refresh_from_db()
    grant = order.items.first().grant
    assert order.fulfillment_status == "fulfilled" and order.attention_reason is None
    assert (grant.expires_at - timezone.now()).days >= 89
    names = {"order_downloads_held", "order_downloads_released", "order_downloads_extended", "order_attention_resolved"}
    assert names <= set(AuditLog.objects.values_list("action", flat=True))
    assert client.post(op(order, "extend"), {"days": ""}).status_code == 422


# --- A12 ---

@pytest.mark.parametrize(("name", "status", "visibility"), [
    ("hide_photo", "done", "hidden"), ("delete_photo", "done", "deleted"), ("reject", "rejected", "visible"),
])
def test_deletion_request(world, client, operator, name, status, visibility):
    req = world.request
    client.post(op(req, name))
    req.refresh_from_db()
    assert (req.status, req.photo.visibility, req.handled_by) == (status, visibility, operator)
    client.post(op(req, "reject"))
    assert logged("deletion_request_closed").count() == 1
    assert "p@example.com" not in str(list(AuditLog.objects.values_list("detail", flat=True)))


# --- A13 ---

def test_failed_work_can_be_retried(world, client):
    from procrastinate.contrib.django.models import ProcrastinateJob

    hook = WebhookEvent.objects.get()
    mail = EmailMessage.objects.get(kind="order_paid")
    client.post(op(mail, "retry"))  # 失敗していないものは動かさない
    assert not logged("emailmessage_retried").exists()
    EmailMessage.objects.update(status="failed")
    before = ProcrastinateJob.objects.count()
    client.post(op(hook, "retry"))
    client.post(listing(EmailMessage), {"_selected_action": [mail.pk], "action": "retry_selected", "index": 0})
    hook.refresh_from_db()
    mail.refresh_from_db()
    assert (hook.status, mail.status) == ("received", "queued")
    assert ProcrastinateJob.objects.count() == before + 2


def test_failed_job_can_be_retried(world, client):
    from django.db import connection
    from procrastinate.contrib.django.models import ProcrastinateJob

    job = ProcrastinateJob.objects.first()
    with connection.cursor() as c:
        c.execute("update procrastinate_jobs set status = 'failed' where id = %s", [job.pk])
    client.post(op(job, "retry"))
    assert ProcrastinateJob.objects.get(pk=job.pk).status == "todo"


# --- A14 ---

def test_brand_color_needs_contrast(staff, site):
    fields = [f.name for f in SiteSettings._meta.fields if f.editable and f.name not in ("created_at", "updated_at")]
    data = {f: getattr(site, f) or "" for f in fields}
    page = staff.post(change(site), data | {"brand_color": "#ffd23f"})
    assert "白い文字が読みにくい" in body(page)
    assert staff.post(change(site), data | {"brand_color": "#123456"}).status_code == 302
    site.refresh_from_db()
    assert site.brand_color == "#123456"
    assert logged("sitesettings_changed").get().detail == {"fields": ["基本の色"]}
    assert contrast_with_white("#767676") > 4.5 > contrast_with_white("#777777")


def test_missing_settings_are_shown(staff):
    page = body(staff.get(change(SiteSettings.load())))
    assert "空の必須項目があります" in page and "<li>運営責任者</li>" in page


# --- A15 ---

def test_operator_accounts(staff, operator):
    new = {"email": "Second@example.com", "display_name": "二人目", "password1": "long-password-77", "password2": "x"}
    add = reverse("admin:accounts_user_add")
    assert "2つのパスワードが違います" in body(staff.post(add, new))
    staff.post(add, new | {"password2": "long-password-77"})
    second = User.objects.get(email="second@example.com")
    assert second.check_password("long-password-77") and second.is_staff
    enroll(second)
    staff.post(op(second, "reset_mfa"))
    assert not Authenticator.objects.filter(user=second).exists()
    staff.post(op(second, "set_password"), {"password1": "other-password-88", "password2": "other-password-88"})
    staff.post(op(second, "stop"))
    second.refresh_from_db()
    assert second.check_password("other-password-88") and not second.is_active
    names = {"user_added", "user_mfa_reset", "user_password_set", "user_stopped"}
    assert names <= set(AuditLog.objects.values_list("action", flat=True))
    assert "other-password-88" not in str(list(AuditLog.objects.values_list("detail", flat=True)))
    assert "example.com" not in str(list(AuditLog.objects.values_list("detail", flat=True)))


@pytest.mark.parametrize("name", ["stop", "reset_mfa"])
def test_operator_cannot_lock_self_out(staff, operator, name):
    User.objects.create_user("b@example.com", PASSWORD)
    staff.post(op(operator, name))
    operator.refresh_from_db()
    assert operator.is_active and staff.get(HOME).status_code == 200


def test_stopped_operator_is_out_at_once(client, operator):
    second = User.objects.create_user("b@example.com", PASSWORD)
    sign_in(client, second)
    assert client.get(HOME).status_code == 200
    User.objects.filter(pk=second.pk).update(is_active=False)
    assert client.get(HOME).status_code == 302
    client.logout()
    assert client.get(login(client, email="b@example.com").url).status_code == 200


# --- A16 ---

def test_history_goes_to_audit_log(world, client):
    client.post(op(world.event, "close"))
    page = client.get(reverse("admin:catalog_event_history", args=[world.event.pk]), follow=True)
    assert page.context["cl"].result_count == 1 and "販売の状態の変更" in body(page)
    assert "前: 販売中、後: 販売終了" in body(page)
