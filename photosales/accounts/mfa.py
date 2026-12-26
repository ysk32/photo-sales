"""二要素認証の状態。allauthの記録に、「このログインで二要素を通ったか」を足す。"""

import time

from allauth.mfa import signals
from allauth.mfa.models import Authenticator
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from photosales.core import audit

SESSION_KEY = "operator_totp"
TIME_KEY = "operator_totp_at"  # 二要素を通った時刻
MAX_AGE_SECONDS = 12 * 60 * 60


def _totp(user):
    return Authenticator.objects.filter(user_id=user.pk, type=Authenticator.Type.TOTP)


def has_totp(user):
    return _totp(user).exists()


def passed_mfa(request):
    """12時間以内に二要素を通り、その認証アプリの登録が今も残っているか。

    時刻も見るのは、ブラウザを閉じてもサーバーのセッションは残り、復元や盗まれたCookieで使えるため。
    リセットすると、前のログインは使えなくなる。
    """
    passed, at = request.session.get(SESSION_KEY), request.session.get(TIME_KEY)
    if not passed or not at or time.time() - at > MAX_AGE_SECONDS:
        return False
    return _totp(request.user).filter(pk=passed).exists()


def mark_passed(request, user):
    totp = _totp(user).first()
    if totp:
        request.session[SESSION_KEY] = totp.pk
        request.session[TIME_KEY] = int(time.time())


@receiver(signals.authenticator_used)
def on_used(request, user, **kwargs):
    """認証アプリか復旧コードを確かめた時（ログインと再確認）。"""
    mark_passed(request, user)


@receiver(signals.authenticator_added)
def on_added(request, user, authenticator, **kwargs):
    if authenticator.type == Authenticator.Type.TOTP:
        audit.record("mfa_enabled", user, request=request, actor="operator")


@receiver(signals.authenticator_removed)
def on_removed(request, user, authenticator, **kwargs):
    if authenticator.type == Authenticator.Type.TOTP:
        audit.record("mfa_disabled", user, request=request, actor="operator")


@receiver(signals.authenticator_reset)
def on_reset(request, user, **kwargs):
    audit.record("recovery_codes_generated", user, request=request, actor="operator")


@receiver(user_logged_in)
def on_login(sender, request, user, **kwargs):
    if request is not None:
        audit.record("login", user, request=request, actor="operator")
