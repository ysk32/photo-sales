"""アクセスコードと閲覧範囲。購入者の画面で写真を出す時は、必ず Scope を通す（R11）。"""

import hashlib
import hmac
import math
import secrets
import unicodedata
from contextvars import ContextVar
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from photosales.catalog.models import Album, Event, Photo
from photosales.core.locks import advisory_lock

from .models import AccessAttempt, AccessCode, AccessCodeAlbum

ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # I・L・O・0・1を除く31文字
CODE_LENGTH = 10
SESSION_KEY = "codes"

# 試行の制限（R7）。(見る範囲, 猶予の回数, 待ち時間の上限)。遮断せず、少しずつ待たせる
WINDOW = timedelta(minutes=15)
DEVICE_LIMIT = (5, 60)
IP_LIMIT = (40, 30)
GLOBAL_LIMIT = (2000, 5)


def normalize(raw):
    """全角・小文字・空白・ハイフンをそろえる。"""
    text = unicodedata.normalize("NFKC", raw or "").upper()
    return "".join(c for c in text if c.isalnum())


def format_code(code):
    """配布用紙では5文字ずつ区切る。"""
    return f"{code[:5]}-{code[5:]}"


def _hmac(value, version=None):
    key = settings.ACCESS_CODE_KEYS[version or settings.ACCESS_CODE_KEY_VERSION]
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


@transaction.atomic
def issue_code(event, albums, *, label="", expires_at=None):
    """コードを作り、(AccessCode, コード本体) を返す。本体を見せられるのはこの時だけ。"""
    albums = list(albums)
    if not albums or any(a.event_id != event.pk for a in albums):
        raise ValueError("コードとアルバムは同じイベントでなければならない")
    plain = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
    code = AccessCode.objects.create(
        event=event, code_hmac=_hmac(plain), key_version=settings.ACCESS_CODE_KEY_VERSION,
        label=label, expires_at=expires_at,
    )
    AccessCodeAlbum.objects.bulk_create(AccessCodeAlbum(access_code=code, album=a) for a in albums)
    return code, plain


@transaction.atomic
def reissue_code(code):
    """新しいコードを作り、古いコードを同時に失効させる。"""
    code = AccessCode.objects.select_for_update().get(pk=code.pk)
    new, plain = issue_code(code.event, code.albums.all(), label=code.label, expires_at=code.expires_at)
    code.replaced_by = new
    code.revoked_at = code.revoked_at or timezone.now()
    code.save()
    return new, plain


def revoke_code(code):
    AccessCode.objects.filter(pk=code.pk, revoked_at=None).update(revoked_at=timezone.now())


def _live(codes):
    return codes.filter(revoked_at=None).filter(Q(expires_at=None) | Q(expires_at__gt=timezone.now()))


def find_code(raw):
    """入力に合うコード。返す値は (コード, 販売終了したイベント)。

    違う・失効・期限切れは区別せず (None, None)。販売が終わっただけなら (None, event)。
    """
    value = normalize(raw)
    if len(value) != CODE_LENGTH:
        return None, None
    hashes = [_hmac(value, v) for v in settings.ACCESS_CODE_KEYS]
    code = _live(AccessCode.objects.filter(code_hmac__in=hashes)).select_related("event").first()
    if code is None:
        return None, None
    event = code.event
    if event.is_on_sale:
        return code, None
    if event.status in ("published", "closed", "purging", "purged"):
        return None, event
    return None, None


def _wait(rows, limit):
    free, longest = limit
    failed = rows.filter(succeeded=False, created_at__gt=timezone.now() - WINDOW)
    count = failed.count()
    if count < free:
        return 0
    delay = min(longest, 2 ** min(count - free + 1, 10))
    last = failed.aggregate(last=Max("created_at"))["last"]
    return max(0, math.ceil((last + timedelta(seconds=delay) - timezone.now()).total_seconds()))


@transaction.atomic
def start_attempt(ip, device):
    """試行を1回分確保し、(待つ秒数, 試行の行) を返す。待つ必要がある時は確保せず、行はNone。

    確かめることと数えることを1つにまとめ、同時に送っても制限を超えられないようにする。
    行は「失敗」で作っておき、結果が分かったら finish_attempt で直す。
    """
    advisory_lock("access_attempt")
    hashes = {"ip_hmac": _hmac(f"ip:{ip}"), "device_hmac": _hmac(f"device:{device}")}
    rows = AccessAttempt.objects
    wait = max(
        _wait(rows.filter(device_hmac=hashes["device_hmac"]), DEVICE_LIMIT),
        _wait(rows.filter(ip_hmac=hashes["ip_hmac"]), IP_LIMIT),
        _wait(rows.all(), GLOBAL_LIMIT),
    )
    return wait, None if wait else rows.create(**hashes, succeeded=False)


def finish_attempt(attempt, succeeded):
    AccessAttempt.objects.filter(pk=attempt.pk).update(succeeded=succeeded)


# この要求で確保した試行 (IP, 端末, 行)
_started = ContextVar("started_attempt", default=None)


def attempt_wait_seconds(ip, device):
    """次に試せるまでの秒数。0なら試行を1回分確保してあるので、続けて record_attempt を呼ぶ。"""
    wait, attempt = start_attempt(ip, device)
    _started.set((ip, device, attempt) if attempt else None)
    return wait


def record_attempt(ip, device, succeeded):
    """attempt_wait_seconds で確保した試行に、結果を書く。確保していなければ、新しく数える。"""
    started = _started.get()
    _started.set(None)
    if started and started[:2] == (ip, device):
        return finish_attempt(started[2], succeeded)
    AccessAttempt.objects.create(
        ip_hmac=_hmac(f"ip:{ip}"), device_hmac=_hmac(f"device:{device}"), succeeded=succeeded
    )


class Scope:
    """今の要求で見てよい範囲。コードの有効性は毎回確かめる。"""

    def __init__(self, codes):
        self.codes = codes

    def __bool__(self):
        return bool(self.codes)

    @property
    def events(self):
        return Event.objects.on_sale().filter(access_codes__in=self.codes).distinct()

    def albums(self, event=None):
        rows = Album.objects.filter(access_codes__in=self.codes, event__in=Event.objects.on_sale())
        if event is not None:
            rows = rows.filter(event=event)
        return rows.select_related("event").distinct()

    def photos(self):
        """見てよい写真（公開中だけ）。買える写真と同じ範囲。"""
        return Photo.objects.filter(album__in=self.albums().order_by().values("pk"), visibility="visible")

    def code_for(self, photo):
        """この写真を見せているコード。注文の明細に控える。"""
        return next((c for c in self.codes if any(a.pk == photo.album_id for a in c.albums.all())), None)


def get_scope(request):
    if not hasattr(request, "_scope"):
        ids = request.session.get(SESSION_KEY, [])
        rows = _live(AccessCode.objects.filter(pk__in=ids, event__in=Event.objects.on_sale()))
        request._scope = Scope(list(rows.prefetch_related("albums"))) if ids else Scope([])
    return request._scope


def had_codes(request):
    """以前は有効なコードを持っていたか。使えなくなった理由を伝えるために使う。"""
    return bool(request.session.get(SESSION_KEY))


def add_code(request, code):
    ids = request.session.get(SESSION_KEY, [])
    if code.pk not in ids:
        request.session[SESSION_KEY] = [*ids, code.pk]
    if hasattr(request, "_scope"):
        del request._scope


def forget_dead_codes(request):
    """使えなくなったコードをセッションから外す。"""
    request.session[SESSION_KEY] = [c.pk for c in get_scope(request).codes]
