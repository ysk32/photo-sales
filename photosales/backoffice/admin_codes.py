"""アクセスコードの一覧、失効、再発行（A07）。発行と印刷はA08。"""

from django.contrib import admin
from django.db.models import Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from photosales.access.models import AccessCode
from photosales.access.services import format_code, reissue_code, revoke_code

from .operations import NOT_NOW, OperationError, OperatorAdmin, link, operation, record


def _can_reissue(code):
    return code.replaced_by_id is None and code.event.status not in ("purging", "purged")


class StateFilter(admin.SimpleListFilter):
    title, parameter_name = "状態", "state"

    def lookups(self, request, model_admin):
        return [("live", "有効"), ("expired", "期限切れ"), ("revoked", "失効")]

    def queryset(self, request, queryset):
        past = Q(expires_at__lte=timezone.now())
        return {
            "live": lambda: queryset.filter(revoked_at=None).exclude(past),
            "expired": lambda: queryset.filter(past, revoked_at=None),
            "revoked": lambda: queryset.exclude(revoked_at=None),
        }.get(self.value(), lambda: queryset)()


@admin.register(AccessCode)
class AccessCodeAdmin(OperatorAdmin):
    can_change = True
    list_display = ["name", "event", "album_names", "state", "expires_at", "created_at"]
    list_filter = [StateFilter, ("event", admin.RelatedOnlyFieldListFilter)]
    list_select_related = ["event"]
    search_fields = ["label", "id"]
    search_help_text = "用途かID"
    list_intro = "コード本体は、発行した時にしか表示できません。分からなくなった時は再発行してください。"
    list_link = ("コードを発行する", "code_issue")
    fields = ["label", "expires_at", "event", "album_names", "state", "replacement", "created_at"]
    readonly_fields = ["event", "album_names", "state", "replacement", "created_at"]
    operation_order = ["reissue", "revoke"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("albums")

    @admin.display(description="用途", ordering="label")
    def name(self, code):
        return str(code)

    @admin.display(description="見られるアルバム")
    def album_names(self, code):
        return "、".join(a.name for a in code.albums.all())

    @admin.display(description="状態")
    def state(self, code):
        if code.revoked_at:
            return "失効（再発行済み）" if code.replaced_by_id else "失効"
        if code.expires_at and code.expires_at <= timezone.now():
            return "期限切れ"
        return "有効" if code.event.is_on_sale else "有効（イベントは販売中ではありません）"

    @admin.display(description="再発行の先")
    def replacement(self, code):
        return str(code.replaced_by) if code.replaced_by else "なし"

    def detail_context(self, request, code):
        return {"note": self.list_intro, "related": [
            ("再発行したコード", link("admin:access_accesscode_change", code.replaced_by_id)),
        ] if code.replaced_by_id else []}

    @operation("失効させる", when=lambda c: c.revoked_at is None, danger=True, confirm=lambda c: [
        "このコードでは、すぐに写真を見られなくなります。元に戻せません。",
        "購入済みの人は、メールのリンクからそのままダウンロードできます。",
    ])
    def revoke(self, request, code, data):
        revoke_code(code)
        record(request, "access_code_revoked", code)
        return "失効させました。"

    @operation("再発行する", when=_can_reissue, confirm=lambda c: [
        "同じアルバムを見られる新しいコードを作り、今のコードを失効させます。",
        "新しいコードは、次の画面に1度だけ表示します。",
    ])
    @sensitive_variables()
    def reissue(self, request, code, data):
        """コード本体は、このPOSTの応答にだけ書く。メッセージ、セッション、記録には残さない。"""
        code = AccessCode.objects.select_for_update().get(pk=code.pk)
        if not _can_reissue(code):  # 同時に2回押された
            raise OperationError(NOT_NOW)
        new, plain = reissue_code(code)
        record(request, "access_code_reissued", code, new_id=new.pk)
        return render(request, "backoffice/code_reissued.html", self.page_context(
            request, new, "新しいコード", code=format_code(plain), album_names=self.album_names(new),
        ))
