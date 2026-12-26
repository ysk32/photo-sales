"""一覧の絞り込み。

Djangoの標準は、候補が1つ以下の時に絞り込みを消し、URLで指定した値も無視して全部の行を出す。
まとめて公開・削除できる一覧では危険なので、指定がある時は必ず効かせ、何で絞り込んだかも画面に出す。
"""

from django.contrib import admin
from django.core.exceptions import ValidationError

UNKNOWN = "見つからない対象"


def filtered(queryset, **lookup):
    """値の形が違う時も、全部の行ではなく0件にする。"""
    try:
        return queryset.filter(**lookup)
    except (ValueError, ValidationError):
        return queryset.none()


class ChoiceFilter(admin.SimpleListFilter):
    """決まった候補から選ぶ。候補にない値を指定された時は0件。"""

    always_shown = False  # 上の「〜だけを表示しています」に出すか

    def has_output(self):
        return self.value() is not None or super().has_output()

    def chosen(self):
        """絞り込んでいる値の名前。絞り込んでいなければNone。"""
        if not self.value():
            return None
        return dict((str(k), v) for k, v in self.lookup_choices).get(self.value(), UNKNOWN)

    def rows(self, queryset, value):
        raise NotImplementedError

    def default_rows(self, queryset):
        return queryset

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return self.default_rows(queryset)
        if value not in {str(k) for k, _ in self.lookup_choices}:
            return queryset.none()
        return self.rows(queryset, value)


class RelatedFilter(admin.RelatedOnlyFieldListFilter):
    """イベントや操作者。一覧に出てくるものだけを候補にするが、指定されたものは候補になくても効かせる。"""

    always_shown = True

    def field_choices(self, field, request, model_admin):
        choices = super().field_choices(field, request, model_admin)
        self.names = {str(pk): name for pk, name in choices}
        for value in self.lookup_val or []:
            if value not in self.names:
                found = filtered(field.remote_field.model._default_manager.all(), pk=value).first()
                self.names[value] = str(found) if found else UNKNOWN
                if found:
                    choices = [(found.pk, str(found)), *choices]
        return choices

    def has_output(self):
        return bool(self.lookup_val or self.lookup_val_isnull) or super().has_output()

    def chosen(self):
        if self.lookup_val:
            return "、".join(self.names[v] for v in self.lookup_val)
        return "なし" if self.lookup_val_isnull else None

    def queryset(self, request, queryset):
        try:
            return super().queryset(request, queryset)
        except admin.options.IncorrectLookupParameters:
            return queryset.none()


def shown_only(changelist):
    """画面の上に出す、今の絞り込み。[(種類, 名前)]"""
    return [
        (spec.title, spec.chosen()) for spec in changelist.filter_specs
        if getattr(spec, "always_shown", False) and spec.chosen()
    ]
