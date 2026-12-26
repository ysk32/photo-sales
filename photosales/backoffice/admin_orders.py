"""注文（A10・A11）。中身は変えられない。できることは操作ボタンだけ。"""

from django import forms
from django.contrib import admin
from django.utils import timezone

from photosales import workflows
from photosales.core.models import SiteSettings
from photosales.delivery.services import grant_state
from photosales.ordering.models import Order
from photosales.payment.gateway import get_gateway

from .admin_catalog import photo_image
from .operations import OperationForm, OperatorAdmin, link, operation, record

PAID = ("paid", "refund_pending")
# 要対応の理由ごとに、次にすること
ATTENTION_HELP = {
    "payment_mismatch": "支払われた金額などが注文と違うため、ダウンロードを始めていません。Stripeの画面で支払いを確かめ、返金してください。",
    "photo_deleted": "購入済みの写真が削除され、ダウンロードできなくなりました。返金するかを決めてください。",
    "refund_failed": "Stripeでの返金が失敗しました。Stripeの画面で理由を確かめてください。",
    "partial_refund": "一部だけ返金されています。ダウンロードは続けられます。止める時は「ダウンロードを止める」を使ってください。",
    "dispute": "購入者がカード会社に異議を申し立てました。期限までにStripeの画面で返答してください。",
}
GRANT_STATE = {
    "ok": "できる", "stopped": "停止中", "photo_deleted": "写真を削除済み", "expired": "期限切れ",
    "used_up": "回数の上限", "not_ready": "未提供",
}
REFUND_STATUS = {
    "pending": "処理中", "requires_action": "操作待ち", "succeeded": "完了", "failed": "失敗", "canceled": "取消",
}
DISPUTE_STATUS = {
    "needs_response": "返答が必要", "under_review": "審査中", "won": "認められた", "lost": "認められなかった",
    "warning_needs_response": "問い合わせ（返答が必要）", "warning_under_review": "問い合わせ（審査中）",
    "warning_closed": "問い合わせ（終了）", "prevented": "取り下げ",
}


class ResendForm(OperationForm):
    new_email = forms.EmailField(
        label="新しい宛先", required=False, max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "off"}),
        help_text="メールアドレスの入力間違いを直す時だけ入力します。空なら、今の宛先に送ります。",
    )

    def clean_new_email(self):
        value = self.cleaned_data["new_email"]
        if not value and not self.obj.buyer_email:
            raise forms.ValidationError("宛先がないため、入力してください")
        return value


class ExtendForm(OperationForm):
    days = forms.IntegerField(label="今日から何日後まで延ばすか", min_value=1, max_value=365, required=False)
    reset_count = forms.BooleanField(label="使った回数を0に戻す", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["days"].initial = SiteSettings.load().download_days

    def clean(self):
        data = super().clean()
        if not self.errors and not data.get("days") and not data.get("reset_count"):
            raise forms.ValidationError("日数を入れるか、回数を戻すかのどちらかを選んでください")
        return data


def _has_grants(order):
    return order.fulfillment_status in ("fulfilled", "suspended")


class AttentionFilter(admin.SimpleListFilter):
    title, parameter_name = "要対応", "attention"

    def lookups(self, request, model_admin):
        return [("any", "すべての要対応"), *Order.ATTENTION]

    def queryset(self, request, queryset):
        if self.value() == "any":
            return queryset.exclude(attention_reason=None)
        return queryset.filter(attention_reason=self.value()) if self.value() else queryset


@admin.register(Order)
class OrderAdmin(OperatorAdmin):
    change_form_template = "backoffice/order_detail.html"
    list_display = [
        "number", "ordered", "attention_reason", "payment_status", "fulfillment_status", "amount", "buyer_email", "event",
    ]
    list_filter = [
        AttentionFilter, "payment_status", "fulfillment_status", ("event", admin.RelatedOnlyFieldListFilter),
        "created_at",
    ]
    list_select_related = ["event"]
    search_fields = ["number", "buyer_email"]
    search_help_text = "注文番号か、購入者のメールアドレス"
    fields = [
        "number", "event", "buyer_email", "ordered", "paid_at", "payment_status", "fulfillment_status", "held",
        "amount", "tax", "seller_name", "invoice_number",
    ]
    readonly_fields = fields
    operation_order = ["resend", "extend", "hold", "release", "resolve"]

    @admin.display(description="注文日時", ordering="created_at")
    def ordered(self, order):
        return f"{timezone.localtime(order.created_at):%Y/%m/%d %H:%M}"

    @admin.display(description="合計（税込）", ordering="total")
    def amount(self, order):
        return f"{order.total:,}円"

    @admin.display(description="うち消費税")
    def tax(self, order):
        return f"{order.tax_amount:,}円"

    @admin.display(description="運営者による停止")
    def held(self, order):
        return "止めている" if order.manual_hold else "なし"

    def object_title(self, order):
        return f"注文 {order.number}"

    def detail_context(self, request, order):
        payment = getattr(order, "payment", None)
        items = list(order.items.select_related("photo", "grant", "order"))
        for item in items:
            item.image = photo_image(item.photo)
            item.photo_url = link("admin:catalog_photo_change", item.photo_id)
            item.state = GRANT_STATE[grant_state(item)]
        return {
            "items": items, "payment": payment,
            "attention": order.get_attention_reason_display(),
            "attention_help": ATTENTION_HELP.get(order.attention_reason, ""),
            "stripe_url": get_gateway().dashboard_url(payment) if payment else None,
            "refunds": [
                (r, REFUND_STATUS.get(r.status, r.status)) for r in payment.refunds.order_by("created_at")
            ] if payment else [],
            "disputes": [
                (d, DISPUTE_STATUS.get(d.status, d.status)) for d in payment.disputes.order_by("created_at")
            ] if payment else [],
            "emails": order.emails.all(),
            "can_refund": order.payment_status in PAID,
        }

    @operation("リンクを送り直す", form=ResendForm, when=lambda o: o.payment_status in PAID, confirm=lambda o: [
        f"今の宛先: {o.buyer_email or 'なし'}",
        "新しいリンクを送ります。前に送ったリンクは使えなくなります。",
        "購入者本人からの依頼か、注文番号や購入日で確かめてから送ってください。",
    ])
    def resend(self, request, order, data):
        new = data["new_email"] if data["new_email"] != order.buyer_email else ""
        workflows.resend_link(order, new_email=new or None)
        if new:
            record(request, "order_email_corrected", order)
        record(request, "order_link_resent", order)
        return "宛先を直して、新しいリンクを送ります。" if new else "新しいリンクを送ります。"

    @operation("期限と回数を延ばす", form=ExtendForm, when=_has_grants, confirm=lambda o: [
        "この注文の写真すべてに反映します。今の期限の方が後なら、期限は変わりません。",
    ])
    def extend(self, request, order, data):
        workflows.extend_grants(order, days=data["days"], reset_count=data["reset_count"])
        record(request, "order_downloads_extended", order, days=data["days"], reset_count=data["reset_count"])
        return "ダウンロードの期限と回数を変えました。"

    @operation("ダウンロードを止める", danger=True, when=lambda o: _has_grants(o) and not o.manual_hold, confirm=lambda o: [
        "購入者は、再開するまでダウンロードできません。返金はされません。",
    ])
    def hold(self, request, order, data):
        workflows.set_manual_hold(order, True)
        record(request, "order_downloads_held", order)
        return "ダウンロードを止めました。"

    @operation("ダウンロードを再開する", when=lambda o: _has_grants(o) and o.manual_hold)
    def release(self, request, order, data):
        order = workflows.set_manual_hold(order, False)
        record(request, "order_downloads_released", order)
        if order.fulfillment_status == "suspended":
            return "運営者による停止は解除しました。返金の処理中か異議申立て中のため、ダウンロードはまだ止まっています。"
        return "ダウンロードを再開しました。"

    @operation("要対応を解消する", when=lambda o: bool(o.attention_reason), confirm=lambda o: [
        f"理由: {o.get_attention_reason_display()}", "必要な対応が済んでいれば、要対応の一覧から外します。",
    ])
    def resolve(self, request, order, data):
        reason = order.attention_reason
        workflows.resolve_attention(order)
        record(request, "order_attention_resolved", order, reason=reason)
        return "要対応を解消しました。"

