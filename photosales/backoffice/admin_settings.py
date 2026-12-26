"""サイト設定（A14）。1行だけなので、一覧は出さずに編集画面を開く。"""

from django import forms
from django.contrib import admin
from django.shortcuts import redirect

from photosales.catalog.models import Event
from photosales.core.models import SiteSettings

from . import legal
from .operations import OperatorAdmin, link

MIN_CONTRAST = 4.5


def contrast_with_white(color):
    """WCAG 2の対比。"""

    def light(value):
        c = int(value, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (light(color[i:i + 2]) for i in (1, 3, 5))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


class SiteSettingsForm(forms.ModelForm):
    class Meta:
        widgets = {"brand_color": forms.TextInput(attrs={"type": "color"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in SiteSettings.REQUIRED:
            if name in self.fields:
                self.fields[name].label += "（販売に必須）"

    def clean(self):
        data = super().clean()
        for name in legal.FIELDS:
            if left := legal.blanks(data.get(name)):
                self.add_error(name, f"埋めていない所が{len(left)}か所あります: {'、'.join(left)}")
        empty = [n for n in SiteSettings.REQUIRED if n in data and not data[n].strip()]
        selling = list(Event.objects.filter(status="published").values_list("name", flat=True)) if empty else []
        for name in empty if selling else []:
            rest = f" ほか{len(selling) - 1}件" if len(selling) > 1 else ""
            self.add_error(name, f"販売中のイベント（{selling[0]}{rest}）があるため、空にできません")
        return data

    def clean_brand_color(self):
        color = self.cleaned_data["brand_color"].upper()
        ratio = contrast_with_white(color)
        if ratio < MIN_CONTRAST:
            raise forms.ValidationError(
                f"白い文字が読みにくい色です（対比 {ratio:.1f}、必要なのは {MIN_CONTRAST} 以上）。もっと濃い色にしてください。"
            )
        return color

    def clean_invoice_number(self):
        return self.cleaned_data["invoice_number"] or None


@admin.register(SiteSettings)
class SiteSettingsAdmin(OperatorAdmin):
    change_form_template = "backoffice/settings_form.html"
    can_change = True
    form = SiteSettingsForm
    fieldsets = [
        ("事業者", {"fields": ["seller_name", "representative", "address", "phone", "email", "invoice_number"],
            "description": "公開ページ、領収書、購入者へのメールに載ります。"}),
        ("見た目", {"fields": ["brand_color"]}),
        ("写真とダウンロード", {"fields": ["watermark_text", "download_days", "download_max_count"], "description":
            "透かしの文字は、これから処理する写真に入ります。すでにある写真は、非公開にしてから「見本を作り直す」で入れ直せます。"
            "期限と上限は、これからの注文に使います。"}),
        ("公開ページの文面", {"fields": [
            "about_text", "tokushoho_text", "privacy_text", "terms_text", "refund_policy_text"],
            "description": legal.NOTE}),
    ]

    def changelist_view(self, request, extra_context=None):
        SiteSettings.load()
        return redirect("admin:core_sitesettings_change", 1)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        SiteSettings.load()
        extra = {"show_save_and_continue": False, "title": "サイト設定", "subtitle": None}
        return super().change_view(request, object_id, form_url, {**extra, **(extra_context or {})})

    def response_post_save_change(self, request, obj):
        return redirect(self.change_url(obj))

    def detail_context(self, request, site):
        return {"missing": site.missing_fields(), "legal_templates": legal.templates(site), "related": [
            ("サービスの案内", link("about")), ("特定商取引法に基づく表記", link("tokushoho")),
            ("プライバシーポリシー", link("privacy")), ("利用規約", link("terms")),
        ]}
