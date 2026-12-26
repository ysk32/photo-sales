"""運営者のログイン。allauthのうち使う画面だけを公開し、ほか（登録、メール変更、再設定など）は404にする。"""

from functools import wraps

from allauth.account import views as account
from allauth.mfa.base import views as mfa
from allauth.mfa.recovery_codes import views as codes
from allauth.mfa.totp import views as totp
from django.contrib.auth import REDIRECT_FIELD_NAME, update_session_auth_hash
from django.shortcuts import redirect
from django.urls import path, reverse, reverse_lazy
from django.views.decorators.cache import never_cache

from .mfa import has_totp, mark_passed, passed_mfa


def mfa_first(view):
    """認証アプリを登録済みの人には、このログインで二要素を通ることを先に求める。

    allauthの再確認はパスワードだけでも通る。登録より前に作ったログインや盗まれたパスワードだけで、
    付け替えや復旧コードの表示ができないようにする。
    """

    @wraps(view)
    @never_cache
    def inner(request, *args, **kwargs):
        if request.user.is_authenticated and has_totp(request.user) and not passed_mfa(request):
            return redirect(reverse("mfa_reauthenticate", query={REDIRECT_FIELD_NAME: request.path}))
        return view(request, *args, **kwargs)

    return inner


def _keep_only_this_login(request):
    """認証アプリの登録が変わると、すべてのログインの印が合わなくなる。今のログインだけを続ける。"""
    update_session_auth_hash(request, request.user)


class ActivateTOTP(totp.ActivateTOTPView):
    """登録の時にコードを確かめているので、そのログインは二要素を通ったとみなす。"""

    def form_valid(self, form):
        response = super().form_valid(form)
        _keep_only_this_login(self.request)
        mark_passed(self.request, self.request.user)
        return response


class ReplaceTOTP(totp.DeactivateTOTPView):
    success_url = reverse_lazy("mfa_activate_totp")

    def form_valid(self, form):
        response = super().form_valid(form)
        _keep_only_this_login(self.request)
        return response


urlpatterns = [
    path("login/", account.login, name="account_login"),
    path("logout/", account.logout, name="account_logout"),
    path("inactive/", account.account_inactive, name="account_inactive"),
    path("reauthenticate/", account.reauthenticate, name="account_reauthenticate"),
    path("password/change/", mfa_first(account.password_change), name="account_change_password"),
    path("2fa/", mfa.index, name="mfa_index"),
    path("2fa/authenticate/", mfa.authenticate, name="mfa_authenticate"),
    path("2fa/reauthenticate/", mfa.reauthenticate, name="mfa_reauthenticate"),
    path("2fa/totp/activate/", mfa_first(ActivateTOTP.as_view()), name="mfa_activate_totp"),
    # 二要素をやめることはできない。外した後は、新しい登録が済むまで管理画面を開けない
    path("2fa/totp/replace/", mfa_first(ReplaceTOTP.as_view()), name="mfa_deactivate_totp"),
    path("2fa/recovery-codes/", mfa_first(codes.view_recovery_codes), name="mfa_view_recovery_codes"),
    path("2fa/recovery-codes/generate/", mfa_first(codes.generate_recovery_codes), name="mfa_generate_recovery_codes"),
    path("2fa/recovery-codes/download/", mfa_first(codes.download_recovery_codes), name="mfa_download_recovery_codes"),
]
