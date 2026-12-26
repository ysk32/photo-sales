"""専用画面 A05（一括アップロード）と A08（コードの発行と印刷）。"""

import json
import re
import threading
import time
from datetime import timedelta

import pytest
from allauth.mfa.models import Authenticator
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from photosales.access.models import AccessCode
from photosales.access.services import find_code
from photosales.accounts.mfa import SESSION_KEY, TIME_KEY
from photosales.backoffice.upload_views import START_LIMIT, natural_key
from photosales.catalog.models import DeletionRequest, Photo
from photosales.core import storage
from photosales.core.models import AuditLog

pytestmark = pytest.mark.django_db


def enter_mfa(client, user):
    """二要素まで済ませた運営者にする。"""
    totp, _ = Authenticator.objects.get_or_create(user=user, type="totp", defaults={"data": {"secret": "x"}})
    client.force_login(user)
    session = client.session
    session[SESSION_KEY], session[TIME_KEY] = totp.pk, int(time.time())
    session.save()
    return client


@pytest.fixture
def op(client, operator):
    return enter_mfa(client, operator)


@pytest.fixture
def album(shop):
    return shop.album(shop.event(), photos=0)


@pytest.fixture
def jobs(monkeypatch):
    """登録したジョブの写真ID。"""
    from photosales.imaging.tasks import process_photo

    found = []
    monkeypatch.setattr(type(process_photo), "defer", lambda self, **kw: found.append(kw["photo_id"]))
    return found


def post(client, name, body):
    return client.post(
        reverse(name), json.dumps(body), content_type="application/json", headers={"Accept": "application/json"}
    )


def start(client, album, *names, size=1000, **extra):
    files = [n if isinstance(n, dict) else {"name": n, "size": size} for n in names]
    return post(client, "backoffice_upload_start", {"album": str(album.pk), "files": files, **extra})


# --- 権限 ---

URLS = [
    ("get", "backoffice_upload"), ("post", "backoffice_upload_publish"), ("post", "backoffice_upload_requeue"),
    ("post", "backoffice_upload_start"), ("post", "backoffice_upload_complete"), ("get", "backoffice_upload_status"),
    ("get", "code_issue"), ("post", "code_issue"),
]


@pytest.mark.parametrize("method,name", URLS)
def test_operator_with_mfa_is_required(client, operator, method, name):
    for who in ("anonymous", "password only"):
        if who != "anonymous":
            client.force_login(operator)
        page = getattr(client, method)(reverse(name))
        assert page.status_code == 302 and "/admin/" not in page.url.split("?")[0]
        assert getattr(client, method)(reverse(name), headers={"Accept": "application/json"}).status_code == 403


def test_buyer_cannot_open_operator_images(client, shop):
    album = shop.album(shop.event(), photos=1)
    shop.enter(client, album)
    url = reverse("backoffice_photo_image", args=[album.photos.get().pk, "thumb"])
    assert "Signature" not in client.get(url).url


def test_api_needs_csrf_token(operator, album):
    strict = enter_mfa(Client(enforce_csrf_checks=True), operator)
    assert start(strict, album, "a.jpg").status_code == 403
    assert not album.photos.exists()


# --- 送信 ---

def test_start_numbers_by_filename_and_answers_in_request_order(op, album, shop):
    shop.photo(album)
    files = start(op, album, "DSC_10.JPG", "DSC_9.JPG", "a.jpg").json()["files"]
    assert [f["tag"] for f in files] == ["0004", "0003", "0002"]
    row = Photo.objects.get(pk=files[0]["photo"])
    assert (row.processing_status, row.visibility, row.original_filename, row.byte_size) == (
        "uploading", "hidden", "DSC_10.JPG", 1000)
    assert row.upload_key.split("?")[0] in files[0]["url"] and "content-length" in files[0]["url"]
    log = AuditLog.objects.get(action="photos_upload_started")
    assert log.actor_type == "operator" and log.detail == {"count": 3, "first": 2, "last": 4}


def test_natural_order():
    names = ["b2.jpg", "10.jpg", "9.jpg", "b10.jpg", "", "B1.jpg"]
    assert sorted(names, key=natural_key) == ["", "9.jpg", "10.jpg", "B1.jpg", "b2.jpg", "b10.jpg"]


def test_resend_reuses_the_row(op, album):
    first = start(op, album, "a.jpg", "b.jpg").json()["files"]
    # 画面を開き直した時は、名前と大きさで見つける
    again = start(op, album, "b.jpg", "a.jpg", "c.jpg").json()["files"]
    assert [f["photo"] for f in again[:2]] == [first[1]["photo"], first[0]["photo"]]
    # 同じ画面からの再送は、行のIDで見つける
    retry = start(op, album, {"name": "a.jpg", "size": 1000, "photo": first[0]["photo"]}).json()["files"]
    assert retry[0]["photo"] == first[0]["photo"]
    assert album.photos.count() == 3


def test_different_files_with_the_same_name_get_their_own_rows(op, album):
    one, two = start(op, album, "a.jpg", "a.jpg").json()["files"]
    assert one["photo"] != two["photo"]
    third = start(op, album, "a.jpg", using=[one["photo"], two["photo"]]).json()["files"][0]
    assert third["photo"] not in (one["photo"], two["photo"])


def test_start_refuses_bad_requests(op, album, shop, settings):
    many = [{"name": f"{n}.jpg", "size": 1} for n in range(START_LIMIT + 1)]
    closed = shop.album(shop.event("済んだ会", status="purging"), photos=0)
    assert start(op, album, *many).status_code == 400
    assert start(op, album).status_code == 400
    assert start(op, album, "a.jpg", size=settings.UPLOAD_MAX_BYTES + 1).status_code == 400
    assert start(op, album, "a.jpg", size=0).status_code == 400
    assert start(op, album, {"name": "a.jpg", "size": "9"}).status_code == 400
    assert start(op, album, {"name": "a.jpg", "size": 9, "photo": "x"}).status_code == 400
    assert start(op, closed, "a.jpg").status_code == 400
    assert op.post(reverse("backoffice_upload_start"), "{", content_type="application/json").status_code == 400
    assert not Photo.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_numbers_do_not_collide_when_sent_at_the_same_time(shop, operator):
    album = shop.album(shop.event(), photos=0)
    clients = [enter_mfa(Client(), operator) for _ in range(5)]
    barrier, codes = threading.Barrier(5), []

    def go(client, n):
        try:
            barrier.wait()
            codes.append(start(client, album, *[f"{n}-{i}.jpg" for i in range(10)]).status_code)
        finally:
            connection.close()

    threads = [threading.Thread(target=go, args=(c, n)) for n, c in enumerate(clients)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert codes == [200] * 5
    assert sorted(album.photos.values_list("number", flat=True)) == list(range(1, 51))


def test_complete_checks_size_and_queues_once(op, album, jobs, monkeypatch):
    pk = start(op, album, "a.jpg").json()["files"][0]["photo"]
    photo = Photo.objects.get(pk=pk)
    for actual in (None, 999):
        monkeypatch.setattr(storage, "size", lambda key, n=actual: n)
        answer = post(op, "backoffice_upload_complete", {"photo": pk}).json()
        assert answer == {"ok": False, "error": "送信が途中で切れています"}
        photo.refresh_from_db()
        assert photo.processing_status == "uploading" and not jobs
    monkeypatch.setattr(storage, "size", lambda key: 1000)
    for _ in range(2):
        assert post(op, "backoffice_upload_complete", {"photo": pk}).json() == {"ok": True}
    photo.refresh_from_db()
    assert (photo.processing_status, photo.error_code, jobs) == ("queued", None, [pk])
    # 完了の返事だけが届かなかった時は、送り直さない
    done = start(op, album, {"name": "a.jpg", "size": 1000, "photo": pk}).json()["files"]
    assert done == [{"photo": pk, "done": True}]


def test_complete_unknown_photo(op):
    for value in ("x", None, "00000000-0000-0000-0000-000000000000"):
        assert post(op, "backoffice_upload_complete", {"photo": value}).status_code == 400


# --- 確認と公開 ---

def test_status_and_page(op, album, shop):
    shop.photo(album, "hidden")
    shop.photo(album, "visible")
    bad = shop.photo(album, "hidden")
    Photo.objects.filter(pk=bad.pk).update(processing_status="rejected", error_code="too_many_pixels")
    counts = op.get(reverse("backoffice_upload_status"), {"album": album.pk}).json()
    assert (counts["ready"], counts["hidden"], counts["visible"], counts["rejected"]) == (2, 1, 1, 1)
    page = op.get(reverse("backoffice_upload"), {"album": album.pk}).content.decode()
    assert "画素数が大きすぎます" in page and "style=" not in page and "Signature" not in page
    assert op.get(reverse("backoffice_upload"), {"album": "x"}).status_code == 200


def test_cautions_are_not_selected(op, album, shop):
    ok, copied, requested, hidden = (shop.photo(album, "hidden") for _ in range(4))
    Photo.objects.filter(pk__in=[ok.pk, copied.pk]).update(sha256=b"1" * 32)
    DeletionRequest.objects.create(photo=requested)
    AuditLog.objects.create(actor_type="operator", action="photo_hidden", target_type="photo", target_id=str(hidden.pk))
    page = op.get(reverse("backoffice_upload"), {"album": album.pk}).content.decode()
    checked = set(re.findall(r'name="photo" value="([^"]+)" checked', page))
    assert checked == {str(ok.pk)}
    assert "0001と同じ写真" in page and "依頼あり" in page and "運営者が非公開にした写真" in page


def test_publish_only_selected_ready_photos_of_the_album(op, album, shop):
    a, _, other_state = (shop.photo(album, "hidden") for _ in range(3))
    Photo.objects.filter(pk=other_state.pk).update(processing_status="failed")
    outside = shop.photo(shop.album(album.event, "2年生", photos=0), "hidden")
    op.post(reverse("backoffice_upload_publish"), {
        "album": album.pk, "photo": [a.pk, other_state.pk, outside.pk],
    })
    assert set(Photo.objects.filter(visibility="visible")) == {a}
    assert AuditLog.objects.get(action="photos_published").detail == {"count": 1, "numbers": [a.number]}


def test_requeue_failed(op, album, shop, jobs):
    bad = shop.photo(album, "hidden")
    Photo.objects.filter(pk=bad.pk).update(processing_status="failed", error_code="storage", attempts=3)
    op.post(reverse("backoffice_upload_requeue"), {"album": album.pk})
    bad.refresh_from_db()
    assert (bad.processing_status, bad.attempts, jobs) == ("queued", 0, [str(bad.pk)])


def test_image_redirects_to_signed_url(op, album, shop):
    photo = shop.photo(album, "hidden")
    url = reverse("backoffice_photo_image", args=[photo.pk, "thumb"])
    response = op.get(url)
    assert response.status_code == 302 and "Signature" in response.url
    assert "no-store" in response["Cache-Control"]
    assert op.get(url.replace("thumb", "original")).status_code == 404
    Photo.objects.filter(pk=photo.pk).update(visibility="deleted")
    assert op.get(url).status_code == 404


# --- コードの発行 ---

def issue(client, event, chosen, **data):
    page = client.get(reverse("code_issue"), {"event": event.pk}).content.decode()
    nonce = re.search(r'name="nonce" value="([^"]+)"', page)[1]
    body = {"event": event.pk, "albums": [a.pk for a in chosen], "count": 3, "nonce": nonce, **data}
    return body, client.post(reverse("code_issue"), body)


def shown(response):
    return re.findall(r'class="slip-code">([^<]+)<', response.content.decode())


def test_issue_shows_working_codes_only_once(op, shop, caplog):
    event = shop.event()
    albums = [shop.album(event), shop.album(event, "2年生", photos=1)]
    body, page = issue(op, event, albums, label="A組配布分")
    codes = shown(page)
    assert page.status_code == 200 and len(set(codes)) == 3 and all(re.fullmatch(r"\w{5}-\w{5}", c) for c in codes)
    for code in codes:
        row, _ = find_code(code)
        assert row.label == "A組配布分" and set(row.albums.all()) == set(albums)
    assert page.content.count(b"<svg") >= 3 and b"style=" not in page.content
    assert "no-store" in page["Cache-Control"]

    # コード本体は、応答のほかには残さない
    plain = codes[0].replace("-", "")
    log = AuditLog.objects.get(action="access_codes_issued")
    kept = json.dumps([log.detail, dict(op.session), page.headers.get("Location")], default=str) + caplog.text
    kept += str(op.cookies)
    assert log.detail["count"] == 3 and plain not in kept and codes[0] not in kept

    # 再読み込みでは発行しない
    again = op.post(reverse("code_issue"), body)
    assert again.status_code == 409 and not shown(again) and AccessCode.objects.count() == 3


def test_issue_validates(op, shop):
    event = shop.event()
    album, foreign = shop.album(event), shop.album(shop.event("別の会"))
    past = (timezone.localdate() - timedelta(days=1)).isoformat()
    for bad in ({"albums": []}, {"count": 0}, {"count": 201}, {"albums": [foreign.pk]}, {"expires_on": past}):
        body, page = issue(op, event, [album], **bad)
        assert page.status_code == 422, bad
    assert not AccessCode.objects.exists()
    # 直してから送れば、同じ画面のまま発行できる
    fixed = op.post(reverse("code_issue"), {**body, "expires_on": timezone.localdate().isoformat(), "count": 1})
    assert len(shown(fixed)) == 1
    assert timezone.localtime(AccessCode.objects.get().expires_at).strftime("%H:%M") == "23:59"
    assert "コードの期限" in fixed.content.decode()


def test_draft_event_can_be_issued_with_a_warning(op, shop):
    event = shop.event(status="draft")
    album = shop.album(event)
    page = op.get(reverse("code_issue"), {"event": event.pk}).content.decode()
    assert "「販売を始める」まで" in page and reverse("admin:catalog_event_change", args=[event.pk]) in page
    _, page = issue(op, event, [album])
    assert len(shown(page)) == 3 and "「販売を始める」を押してください" in page.content.decode()


def test_ended_event_is_refused(op, shop):
    event = shop.event(ends_in=timedelta(hours=-1))
    album = shop.album(event)
    page = op.post(reverse("code_issue"), {"event": event.pk, "albums": [album.pk], "count": 1, "nonce": "x"})
    assert not shown(page) and not AccessCode.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_double_click_issues_once(shop, operator):
    event = shop.event()
    album = shop.album(event, photos=1)
    op = enter_mfa(Client(), operator)
    page = op.get(reverse("code_issue"), {"event": event.pk}).content.decode()
    body = {
        "event": event.pk, "albums": [album.pk], "count": 2,
        "nonce": re.search(r'name="nonce" value="([^"]+)"', page)[1],
    }
    barrier, codes = threading.Barrier(2), []

    def go():
        twin = Client()
        twin.cookies = op.cookies
        try:
            barrier.wait()
            codes.append(twin.post(reverse("code_issue"), body).status_code)
        finally:
            connection.close()

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200, 409] and AccessCode.objects.count() == 2


@pytest.mark.parametrize("text", ["2099/01/20", "2099年1月20日", "2099-01-20", "２０９９／１／２０"])
def test_issue_accepts_japanese_dates(op, shop, text):
    event = shop.event()
    _, page = issue(op, event, [shop.album(event)], count=1, expires_on=text)
    assert page.status_code == 200, text
    assert timezone.localtime(AccessCode.objects.get().expires_at).strftime("%Y%m%d %H%M") == "20990120 2359"
    assert "例: 2027/01/20" in op.get(reverse("code_issue"), {"event": event.pk}).content.decode()


def test_printed_number_finds_the_code(op, shop):
    event = shop.event()
    _, page = issue(op, event, [shop.album(event)], count=3)
    html = page.content.decode()
    printed = [int(n) for n in re.findall(r'class="slip-number">管理番号 (\d+)<', html)]
    by_code = [find_code(c)[0].pk for c in shown(page)]
    assert printed == by_code
    listing = reverse("admin:access_accesscode_changelist")
    for q, count in ((printed[1], 1), (f"{printed[0]}-{printed[2]}", 3), (f"{printed[0]}〜{printed[1]}", 2),
                     (f"{printed[0]}、{printed[2]}", 2), (max(printed) + 1, 0)):
        assert op.get(listing, {"q": q}).context["cl"].result_count == count, q
    assert f"管理番号: <strong>{printed[0]}-{printed[2]}</strong>" in html


def test_publish_tells_the_next_step(op, shop):
    event = shop.event(status="draft")
    album = shop.album(event, photos=0)
    photo = shop.photo(album, "hidden")
    page = op.get(reverse("backoffice_upload"), {"album": album.pk}).content.decode()
    assert "「販売を始める」まで" in page and "イベントを公開" not in page
    after = op.post(reverse("backoffice_upload_publish"), {"album": album.pk, "photo": [photo.pk]}, follow=True)
    html = after.content.decode()
    assert "1枚を公開しました" in html and "で「販売を始める」を押すと" in html
    assert f'href="{reverse("admin:catalog_event_change", args=[event.pk])}"' in html


def test_event_without_albums_is_guided(op, shop):
    event = shop.event("アルバムなしの会", status="draft")
    fix = f'{reverse("admin:catalog_event_change", args=[event.pk])}#albums-group'
    for url in (reverse("backoffice_upload"), f'{reverse("code_issue")}?event={event.pk}'):
        html = op.get(url).content.decode()
        assert fix in html and "アルバムを追加する" in html, url
    assert "アルバムなしの会" in op.get(reverse("backoffice_upload")).content.decode()
