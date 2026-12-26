"""運営者のログイン。allauthのうち使う画面だけを公開し、ほか（登録、メール変更、再設定など）は404にする。"""

from allauth.account import views as account
from allauth.mfa.base import views as mfa
from allauth.mfa.recovery_codes import views as codes
from allauth.mfa.totp import views as totp
from django.urls import path, reverse_lazy
from django.views.decorators.cache import never_cache

from .mfa import mark_passed


class ActivateTOTP(totp.ActivateTOTPView):
    """登録の時にコードを確かめているので、そのログインは二要素を通ったとみなす。"""

    def form_valid(self, form):
        response = super().form_valid(form)
        mark_passed(self.request, self.request.user)
        return response


urlpatterns = [
    path("login/", account.login, name="account_login"),
    path("logout/", account.logout, name="account_logout"),
    path("inactive/", account.account_inactive, name="account_inactive"),
    path("reauthenticate/", account.reauthenticate, name="account_reauthenticate"),
    path("password/change/", account.password_change, name="account_change_password"),
    path("2fa/", mfa.index, name="mfa_index"),
    path("2fa/authenticate/", mfa.authenticate, name="mfa_authenticate"),
    path("2fa/reauthenticate/", mfa.reauthenticate, name="mfa_reauthenticate"),
    path("2fa/totp/activate/", never_cache(ActivateTOTP.as_view()), name="mfa_activate_totp"),
    # 二要素をやめることはできない。外した後は、新しい登録が済むまで管理画面を開けない
    path(
        "2fa/totp/replace/",
        totp.DeactivateTOTPView.as_view(success_url=reverse_lazy("mfa_activate_totp")),
        name="mfa_deactivate_totp",
    ),
    path("2fa/recovery-codes/", codes.view_recovery_codes, name="mfa_view_recovery_codes"),
    path("2fa/recovery-codes/generate/", codes.generate_recovery_codes, name="mfa_generate_recovery_codes"),
    path("2fa/recovery-codes/download/", codes.download_recovery_codes, name="mfa_download_recovery_codes"),
]
