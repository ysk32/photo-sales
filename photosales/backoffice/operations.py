"""管理画面の土台。権限、操作ボタン、確認画面、操作記録をここにまとめる。

状態を変える操作は @operation を付けたメソッドにする。GETは確認画面、POSTは実行になる。
"""

from urllib.parse import urlencode

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.widgets import AdminDateWidget, AdminSplitDateTime
from django.db import models, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, path, reverse
from django.utils.html import format_html

from photosales.core import audit
from photosales.core.transitions import InvalidTransition

from .dates import DATE_HINT, DATETIME_HINT, DateField, DateTimeField
from .filters import shown_only

NOT_NOW = "今の状態では、この操作はできません。画面の表示が古くなっていたため、読み込み直しました。"


class OperationError(Exception):
    """運営者に見せる理由。変更はすべて取り消す。"""


class NothingChanged(OperationError):
    """することがなかった。失敗ではないが、「できた」とも言わない。"""


def operation(label, *, when=None, confirm=None, form=None, danger=False, new_tab=False):
    """操作を定義する。

    メソッドは (request, obj, data) を受け取り、結果の文かHttpResponseを返す。
    when(obj): ボタンを出す条件。実行の直前にもう一度確かめる。
    confirm(obj): 確認画面に出す文の一覧。渡すと、ボタンの前に確認画面をはさむ。
    """

    def mark(method):
        method.operation = {
            "name": method.__name__, "label": label, "when": when or (lambda obj: True),
            "confirm": confirm, "form": form, "danger": danger, "new_tab": new_tab,
            "ask": bool(confirm or form),
        }
        return method

    return mark


def link(name, *args, **query):
    """管理画面のURL。まだ無い画面ならNone。"""
    try:
        url = reverse(name, args=args)
    except NoReverseMatch:
        return None
    return f"{url}?{urlencode(query)}" if query else url


def selling_step(event):
    """写真を公開した後の、次にすること。イベントを販売していなければ、その画面へのリンクを出す。"""
    label = {"draft": "販売を始める", "closed": "販売を再開する"}.get(event.status)
    if not label:
        return ""
    return format_html(
        '購入者にはまだ見えません。<a href="{}">「{}」の画面</a>で「{}」を押すと見えます。',
        link("admin:catalog_event_change", event.pk), event.name, label,
    )


def record(request, action, target, **detail):
    return audit.record(action, target, request=request, actor="operator", detail=detail)


class OperatorPermission:
    """管理画面に入れる人（二要素を通った運営者）は全員同じ権限。できることは画面ごとに決める。"""

    can_add = can_change = can_delete = False

    def has_module_permission(self, request):
        return self.admin_site.has_permission(request)

    def has_view_permission(self, request, obj=None):
        return self.admin_site.has_permission(request)

    def has_add_permission(self, request, obj=None):
        return self.can_add and self.admin_site.has_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.can_change and self.admin_site.has_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.can_delete and self.admin_site.has_permission(request)


class OperatorAdmin(OperatorPermission, admin.ModelAdmin):
    change_form_template = "backoffice/change_form.html"
    change_list_template = "backoffice/change_list.html"
    list_per_page = 50
    show_full_result_count = False
    actions_selection_counter = True
    list_intro = ""
    list_link = None  # (文, url名)
    formfield_overrides = {
        models.DateField: {"form_class": DateField, "widget": AdminDateWidget},
        models.DateTimeField: {"form_class": DateTimeField, "widget": AdminSplitDateTime},
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        hint = {DateField: DATE_HINT, DateTimeField: DATETIME_HINT}.get(type(field))
        if hint:
            field.help_text = f"{field.help_text} {hint}".strip()
        return field

    # --- 操作 ---

    def operations(self):
        for name in dir(type(self)):
            spec = getattr(getattr(type(self), name, None), "operation", None)
            if spec:
                yield spec

    def operation_url(self, name, obj):
        o = self.opts
        return reverse(f"admin:{o.app_label}_{o.model_name}_operation", args=[obj.pk, name])

    def available(self, request, obj):
        found = [
            spec | {"url": self.operation_url(spec["name"], obj)} for spec in self.operations() if spec["when"](obj)
        ]
        order = getattr(self, "operation_order", [])
        return sorted(found, key=lambda s: order.index(s["name"]) if s["name"] in order else len(order))

    def get_urls(self):
        o = self.opts
        return [
            path(
                "<path:object_id>/operation/<slug:name>/", self.admin_site.admin_view(self.operation_view),
                name=f"{o.app_label}_{o.model_name}_operation",
            ),
            *super().get_urls(),
        ]

    def change_url(self, obj):
        return reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_change", args=[obj.pk])

    def operation_view(self, request, object_id, name):
        obj = self.get_object(request, object_id)
        spec = next((s for s in self.operations() if s["name"] == name), None)
        if obj is None or spec is None:
            raise Http404
        if not spec["when"](obj):
            messages.error(request, NOT_NOW)
            return redirect(self.change_url(obj))
        bound = {"data": request.POST} if request.method == "POST" else {}
        form = spec["form"](obj=obj, **bound) if spec["form"] else None
        if request.method == "POST" and (form is None or form.is_valid()):
            return self.run_operation(request, obj, spec, form.cleaned_data if form else {})
        response = render(request, "backoffice/confirm.html", self.page_context(
            request, obj, spec["label"], operation=spec, form=form,
            lines=spec["confirm"](obj) if spec["confirm"] else [],
        ))
        response.status_code = 422 if form and form.errors else 200
        return response

    def run_operation(self, request, obj, spec, data):
        try:
            with transaction.atomic():
                result = getattr(self, spec["name"])(request, obj, data)
        except (OperationError, InvalidTransition) as exc:
            level = messages.WARNING if isinstance(exc, NothingChanged) else messages.ERROR
            messages.add_message(request, level, str(exc) if isinstance(exc, OperationError) else NOT_NOW)
            return redirect(self.change_url(obj))
        if isinstance(result, HttpResponse):
            return result
        messages.success(request, result)
        return redirect(self.change_url(obj))

    def page_context(self, request, obj, title, **extra):
        return {
            **self.admin_site.each_context(request), "opts": self.opts, "original": obj, "title": title,
            "object_title": self.object_title(obj) if obj else "",
            "back_url": self.change_url(obj) if obj else None, "media": self.media, **extra,
        }

    # --- まとめて操作 ---

    def each(self, request, queryset, run, done, skipped=0):
        """1件ずつ独立に行い、できた数とできなかった数を伝える。"""
        ok = 0
        for obj in queryset:
            try:
                with transaction.atomic():
                    run(obj)
                ok += 1
            except (OperationError, InvalidTransition):
                skipped += 1
        if ok:
            messages.success(request, f"{ok}件を{done}。")
        if skipped:
            messages.warning(request, f"{skipped}件は、今の状態ではできないため変えていません。")

    def confirm_selected(self, request, queryset, *, action, title, label, lines):
        """まとめて操作の確認画面。"""
        return render(request, "backoffice/confirm.html", self.page_context(
            request, None, title, lines=lines, operation={"label": label, "danger": True},
            hidden=[(ACTION_CHECKBOX_NAME, pk) for pk in queryset.values_list("pk", flat=True)]
            + [("action", action), ("confirmed", "1")],
            back_url=request.get_full_path(),
        ))

    # --- 画面 ---

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        extra = {"show_save_and_add_another": False}
        if obj:
            extra |= {
                "operations": self.available(request, obj), "title": self.object_title(obj), "subtitle": None,
                "object_title": self.object_title(obj), **self.detail_context(request, obj),
            }
        return super().change_view(request, object_id, form_url, {**extra, **(extra_context or {})})

    def object_title(self, obj):
        """見出しとパンくずに出す名前。"""
        return str(obj)

    def detail_context(self, request, obj):
        return {}

    def changelist_view(self, request, extra_context=None):
        text, name = self.list_link or ("", None)
        extra = {"title": self.opts.verbose_name_plural, "list_intro": self.list_intro, "list_link": {"text": text, "url": link(name)} if name else None}
        if "e" in request.GET:
            messages.warning(request, "絞り込みの指定を読み取れなかったため、絞り込まずに表示しています。")
        response = super().changelist_view(request, {**extra, **(extra_context or {})})
        context = getattr(response, "context_data", None) or {}
        if "cl" in context:
            context["showing"] = self.showing(request, context["cl"])
        return response

    def showing(self, request, changelist):
        """絞り込みを画面の上に文で出す。[(種類, 名前)]"""
        return shown_only(changelist)

    # --- 記録。標準の履歴ではなく、操作記録（A16）にまとめる ---

    def log_addition(self, request, obj, message):
        record(request, f"{self.opts.model_name}_added", obj)

    def log_change(self, request, obj, message):
        done = {"added": "を追加", "changed": "を変更", "deleted": "を削除"}
        changes = [
            *(str(f) for m in message for f in m.get("changed", {}).get("fields", []) if "name" not in m["changed"]),
            *(f"{part['name']}{done[kind]}" for m in message for kind, part in m.items() if "name" in part),
        ]
        if changes:
            record(request, f"{self.opts.model_name}_changed", obj, fields=changes)

    def log_deletions(self, request, queryset):
        for obj in queryset:
            record(request, f"{self.opts.model_name}_deleted", obj)

    def history_view(self, request, object_id, extra_context=None):
        return redirect(link("admin:core_auditlog_changelist", target_type=self.opts.model_name, target_id=object_id))


class OperationForm(forms.Form):
    """操作の確認画面で入力するフォーム。"""

    def __init__(self, *args, obj, **kwargs):
        self.obj = obj
        super().__init__(*args, **kwargs)

