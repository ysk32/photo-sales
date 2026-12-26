from allauth.account.adapter import DefaultAccountAdapter
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from photosales.core.net import rate_limit_ip


class OperatorAdapter(DefaultAccountAdapter):
    error_messages = DefaultAccountAdapter.error_messages | {
        "email_password_mismatch": "メールアドレスかパスワードが違います。",
        "enter_current_password": "今のパスワードが違います。",
        "incorrect_password": "パスワードが違います。",
        "too_many_login_attempts": "続けて間違えたため、しばらくログインできません。5分ほど待ってからお試しください。",
        "rate_limited": "続けて間違えたため、しばらく確認できません。5分ほど待ってからお試しください。",
    }

    def is_open_for_signup(self, request):
        """運営者はA15で作る。外からの登録は受け付けない。"""
        return False

    def get_client_ip(self, request):
        """試行の制限に使うIP。ほかの記録と同じく、信頼できるプロキシの分だけ見る。"""
        ip = rate_limit_ip(request)
        if not ip:
            raise PermissionDenied("接続元のIPを確認できません")
        return ip

    def get_logout_redirect_url(self, request):
        return reverse("account_login")

    def get_password_change_redirect_url(self, request):
        return reverse("admin:index")
