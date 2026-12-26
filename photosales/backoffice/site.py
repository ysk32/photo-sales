from django.apps import apps
from django.contrib.admin import AdminSite
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

# 一覧とパンくずに出す名前と並び順
SECTIONS = {
    "catalog": ("イベントと写真", ["Event", "Photo", "DeletionRequest", "PriceList"]),
    "access": ("アクセスコード", ["AccessCode"]),
    "ordering": ("注文とメール", ["Order", "EmailMessage"]),
    "payment": ("Stripeからの通知", ["WebhookEvent"]),
    "procrastinate": ("裏側の処理", ["ProcrastinateJob"]),
    "core": ("設定と記録", ["SiteSettings", "AuditLog"]),
    "accounts": ("運営者", ["User"]),
}


class OperatorAdminSite(AdminSite):
    site_header = site_title = "写真販売の管理"
    index_title = "要対応の一覧"
    index_template = "backoffice/dashboard.html"
    site_url = None
    empty_value_display = "なし"

    def register(self, model_or_iterable, admin_class=None, **options):
        """自作の画面だけを登録する。

        allauthなどの標準の画面は、二要素の秘密の値を表示したり、二要素のない運営者を作れたりする。
        """
        if admin_class is not None and admin_class.__module__.startswith("photosales."):
            super().register(model_or_iterable, admin_class, **options)

    def has_permission(self, request):
        from .access import is_operator

        return is_operator(request)

    # ログインとパスワードはallauthの画面にまとめ、入口を二重にしない

    def login(self, request, extra_context=None):
        from .access import redirect_to_entry

        target = request.GET.get(REDIRECT_FIELD_NAME, "")
        if not url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()):
            target = reverse("admin:index")
        if self.has_permission(request):
            return redirect(target)
        return redirect_to_entry(request, target)

    def logout(self, request, extra_context=None):
        from allauth.account.views import logout

        return require_POST(logout)(request)

    def password_change(self, request, extra_context=None):
        return redirect("account_change_password")

    def password_change_done(self, request, extra_context=None):
        return redirect("admin:index")

    def get_app_list(self, request, app_label=None):
        found = self._build_app_dict(request, app_label)
        result = []
        for label, (_, names) in SECTIONS.items():
            if section := found.get(label):
                section["models"].sort(key=lambda m: names.index(m["object_name"]))
                result.append(section)
        return result

    def index(self, request, extra_context=None):
        from .dashboard import context

        return super().index(request, {**context(), **(extra_context or {})})


def name_sections():
    for label, (name, _) in SECTIONS.items():
        apps.get_app_config(label).verbose_name = name
    job = apps.get_model("procrastinate", "ProcrastinateJob")._meta
    job.verbose_name = job.verbose_name_plural = "ジョブ"
