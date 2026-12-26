"""アクセスコードの一覧、失効、再発行（A07）。発行と印刷はA08。"""

import re
import unicodedata

from django.contrib import admin
from django.db.models import Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from photosales.access.models import AccessCode
from photosales.access.services import format_code, reissue_code, revoke_code

from .filters import ChoiceFilter, RelatedFilter
from .names import code_name
from .operations import NOT_NOW, OperationError, OperatorAdmin, link, operation, record


def _can_reissue(code):
    return code.replaced_by_id is None and code.event.status not in ("purging", "purged")


class StateFilter(ChoiceFilter):
    title, parameter_name = "状態", "state"

    def lookups(self, request, model_admin):
        return [("live", "有効"), ("expired", "期限切れ"), ("revoked", "失効")]

    def rows(self, queryset, value):
        past = Q(expires_at__lte=timezone.now())
        return {
            "live": lambda: queryset.filter(revoked_at=None).exclude(past),
            "expired": lambda: queryset.filter(past, revoked_at=None),
            "revoked": lambda: queryset.exclude(revoked_at=None),
        }[value]()


def parse_numbers(text):
    """「12 15 101-108」の形。管理番号でなければNone。"""
    text = unicodedata.normalize("NFKC", text)
    ranges = []
    for word in re.sub(r"\s*[-〜~ー–−]\s*", "-", re.sub(r"[、,]", " ", text)).split():
        match = re.fullmatch(r"(\d{1,18})(?:-(\d{1,18}))?", word)
        if not match:
            return None
        ranges.append((int(match[1]), int(match[2] or match[1])))
    return ranges


def number_ranges(numbers):
    """続いた番号を「101-108」にまとめる。この文のまま一覧で探せる。"""
    result = []
    for n in sorted(numbers):
        if result and result[-1][1] == n - 1:
            result[-1][1] = n
        else:
            result.append([n, n])
    return " ".join(f"{a}-{b}" if a != b else str(a) for a, b in result)


@admin.register(AccessCode)
class AccessCodeAdmin(OperatorAdmin):
    can_change = True
    list_display = ["number", "name", "event", "album_names", "state", "expires_at", "created_at"]
    list_display_links = ["number", "name"]
    list_filter = [StateFilter, ("event", RelatedFilter)]
    list_select_related = ["event"]
    search_fields = ["label"]
    search_help_text = "配布用紙の管理番号（例: 12、続けて探す時は 101-108）か、用途"
    list_intro = "配布用紙の右下にある管理番号で、どのコードかを確かめられます。コード本体は、発行した時にしか表示できません。分からなくなった時は再発行してください。"
    list_link = ("コードを発行する", "code_issue")
    fields = ["number", "label", "expires_at", "event", "album_names", "state", "replacement", "created_at"]
    readonly_fields = ["number", "event", "album_names", "state", "replacement", "created_at"]
    operation_order = ["reissue", "revoke"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("albums")

    def get_search_results(self, request, queryset, search_term):
        ranges = parse_numbers(search_term) if search_term.strip() else None
        if not ranges:
            return super().get_search_results(request, queryset, search_term)
        wanted = Q()
        for first, last in ranges:
            wanted |= Q(pk__range=(first, last))
        return queryset.filter(wanted), False

    def object_title(self, code):
        return code_name(code)

    @admin.display(description="管理番号", ordering="id")
    def number(self, code):
        return code.pk

    @admin.display(description="用途", ordering="label")
    def name(self, code):
        return code.label or "なし"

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
        return code_name(code.replaced_by) if code.replaced_by else "なし"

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
