"""運営者の画面を開ける条件。管理画面（site.py）と専用画面（A05・A08）で同じものを使う。"""

from functools import wraps
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache

from photosales.accounts.mfa import has_totp, passed_mfa


def is_operator(request):
    """有効な運営者で、二要素を設定済みで、このログインで二要素を通っている。"""
    user = request.user
    return user.is_authenticated and user.is_active and user.is_staff and passed_mfa(request)


def redirect_to_entry(request, next_url=None):
    """条件を満たさない人を、次にすることの画面へ送る（ログイン → 二要素の設定 → 二要素の確認）。"""
    if next_url is None:
        # POSTの途中で切れた時は、同じURLをGETで開けないことがあるのでホームへ戻す
        next_url = request.get_full_path() if request.method == "GET" else reverse("admin:index")
    user = request.user
    if not user.is_authenticated:
        name = "account_login"
    elif not (user.is_active and user.is_staff):
        raise PermissionDenied
    elif not has_totp(user):
        name = "mfa_activate_totp"
    else:
        name = "mfa_reauthenticate"
    return redirect(f"{reverse(name)}?{urlencode({'next': next_url})}")


def operator_required(view):
    """運営者だけが開けるビューにする。JSONを求める要求（fetch）には、転送せず403を返す。"""

    @wraps(view)
    @never_cache
    def wrapper(request, *args, **kwargs):
        if is_operator(request):
            return view(request, *args, **kwargs)
        if "application/json" in request.headers.get("Accept", ""):
            return JsonResponse({"error": "ログインし直してください"}, status=403)
        return redirect_to_entry(request)

    return wrapper
