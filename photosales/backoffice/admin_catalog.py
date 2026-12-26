"""イベントとアルバム（A03・A04）、写真（A06）、価格表（A09）、削除依頼（A12）。"""

from django import forms
from django.contrib import admin, messages
from django.db.models import Count, Q
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.utils.html import format_html

from photosales import workflows
from photosales.catalog.models import Album, DeletionRequest, Event, Photo, PriceList, Product
from photosales.core import storage
from photosales.imaging.services import requeue_photo
from photosales.ordering.models import Order
from photosales.ordering.services import active_items_with_photo

from .operations import OperationError, OperatorAdmin, OperatorPermission, link, operation, record

STOPPED = ("purging", "purged")


def photo_image(photo, size="thumb"):
    """写真の見本。まだ無い時と消した後は、理由を文で出す。"""
    url = link("backoffice_photo_image", photo.pk, size)
    if photo.visibility == "deleted" or not getattr(photo, f"{size}_key") or url is None:
        return "削除済み" if photo.visibility == "deleted" else "見本はまだありません"
    return format_html('<img class="photo-{}" src="{}" alt="写真 {}" loading="lazy">', size, url, photo.tag)


def tag(number):
    return format_html('<span class="tag">{}</span>', number)


# --- A03・A04 イベントとアルバム ---

class AlbumInline(OperatorPermission, admin.TabularInline):
    model = Album
    fields = ["name", "sort_order", "contents"]
    readonly_fields = ["contents"]
    extra = 1
    can_add = can_change = can_delete = True

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request, obj) and not (obj and obj.status in STOPPED)

    has_change_permission = has_delete_permission = has_add_permission

    def get_queryset(self, request):
        alive = Count("photos", filter=~Q(photos__visibility="deleted"))
        return super().get_queryset(request).annotate(photo_count=alive)

    @admin.display(description="写真")
    def contents(self, album):
        if not album or album._state.adding:
            return "保存すると、写真を送れます"
        photos = link("admin:catalog_photo_changelist", album__id__exact=album.pk)
        upload = link("backoffice_upload", album=album.pk)
        row = format_html('<a href="{}">{}枚</a>', photos, album.photo_count)
        return format_html('{}　<a href="{}">写真を送る</a>', row, upload) if upload else row


@admin.register(Event)
class EventAdmin(OperatorAdmin):
    can_add = can_change = True
    inlines = [AlbumInline]
    list_display = ["name", "state", "shot_on", "sales_end_at", "photo_count", "order_count"]
    list_filter = ["status"]
    search_fields = ["name"]
    operation_order = ["publish", "reopen", "unpublish", "close"]
    fieldsets = [
        (None, {"fields": ["name", "shot_on", "price_list"]}),
        ("期間", {"fields": ["sales_end_at", "purge_after"], "description":
            "販売終了を過ぎると、コードでは写真を見られなくなります。保存期限を過ぎると、写真のファイルを削除します。"}),
    ]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            photos_n=Count("photos", filter=~Q(photos__visibility="deleted"), distinct=True),
            orders_n=Count("orders", filter=Q(orders__paid_at__isnull=False), distinct=True),
        )

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and not (obj and obj.status in STOPPED)

    @admin.display(description="状態", ordering="status")
    def state(self, event):
        if event.status == "published" and not event.is_on_sale:
            return "販売終了（終了日時を過ぎた）"
        return event.get_status_display()

    @admin.display(description="写真", ordering="photos_n")
    def photo_count(self, event):
        return f"{event.photos_n:,}枚"

    @admin.display(description="支払い済みの注文", ordering="orders_n")
    def order_count(self, event):
        return f"{event.orders_n:,}件"

    def get_changeform_initial_data(self, request):
        """価格表が1つだけなら選んでおく。"""
        only = PriceList.objects.all()[:2]
        return {"price_list": only[0].pk} if len(only) == 1 else {}

    def detail_context(self, request, event):
        pk = event.pk
        blocked = workflows.publish_blockers(event) if event.status in ("draft", "closed") else []
        return {
            "state": self.state(event),
            "blockers": [{"text": text, "fix": self.fix_for(event, text)} for text in blocked],
            "related": [
                ("写真", link("admin:catalog_photo_changelist", event__id__exact=pk)),
                ("コード", link("admin:access_accesscode_changelist", event__id__exact=pk)),
                ("コードを発行する", link("code_issue", event=pk)),
                ("注文", link("admin:ordering_order_changelist", event__id__exact=pk)),
            ],
        }

    def fix_for(self, event, text):
        """公開できない理由を直す画面。(文, URL)"""
        fixes = [
            ("公開中の写真", ("写真を公開する", link("admin:catalog_photo_changelist", event__id__exact=event.pk))),
            ("価格表", ("価格表を開く", link("admin:catalog_pricelist_change", event.price_list_id))),
            ("販売終了", ("販売終了を変える", "#id_sales_end_at_0")),
            ("サイト設定", ("サイト設定を開く", link("admin:core_sitesettings_change", 1))),
        ]
        return next((fix for start, fix in fixes if text.startswith(start)), None)

    def _change(self, request, event, new, done):
        old = event.status
        try:
            workflows.change_event_status(event, new)
        except workflows.PublishBlocked as exc:
            raise OperationError("。".join(exc.reasons)) from exc
        record(request, "event_status_changed", event, before=old, after=new)
        return done

    @operation("販売を始める", when=lambda e: e.status == "draft")
    def publish(self, request, event, data):
        return self._change(request, event, "published", "販売を始めました。コードを持つ人が写真を見られます。")

    @operation("販売を再開する", when=lambda e: e.status == "closed")
    def reopen(self, request, event, data):
        return self._change(request, event, "published", "販売を再開しました。")

    @operation("準備中に戻す", when=lambda e: e.status == "published" and not e.orders.exists())
    def unpublish(self, request, event, data):
        return self._change(request, event, "draft", "準備中に戻しました。コードを入れても写真は見られません。")

    @operation("販売を終了する", when=lambda e: e.status == "published", danger=True, confirm=lambda e: [
        "コードで写真を見ることも、買うこともできなくなります。",
        "購入済みの人は、期限までダウンロードできます。",
        "販売終了の日時を先に延ばせば、後から再開できます。",
    ])
    def close(self, request, event, data):
        return self._change(request, event, "closed", "販売を終了しました。")


# --- A06 写真 ---

class AlbumFilter(admin.SimpleListFilter):
    """選んだイベントの中のアルバムだけを並べる。"""

    title, parameter_name = "アルバム", "album__id__exact"

    def lookups(self, request, model_admin):
        albums = Album.objects.select_related("event")
        event = request.GET.get("event__id__exact")
        try:
            rows = list(albums.filter(event=event) if event else albums.filter(pk=request.GET.get(self.parameter_name)))
        except (ValueError, forms.ValidationError):
            rows = []
        return [(str(a.pk), a.name if event else str(a)) for a in rows]

    def queryset(self, request, queryset):
        return queryset.filter(album=self.value()) if self.value() else queryset


class VisibilityFilter(admin.SimpleListFilter):
    """削除済みは、選んだ時だけ出す。"""

    title, parameter_name = "公開", "visibility"

    def lookups(self, request, model_admin):
        return Photo.VISIBILITY

    def choices(self, changelist):
        first, *rest = super().choices(changelist)
        return [first | {"display": "削除済み以外"}, *rest]

    def queryset(self, request, queryset):
        return queryset.filter(visibility=self.value()) if self.value() else queryset.exclude(visibility="deleted")


def paid_orders(photos):
    return Order.objects.filter(
        items__photo__in=photos, payment_status__in=["paid", "refund_pending"]
    ).distinct().count()


def delete_lines(photos, count):
    orders = paid_orders(photos)
    return [
        "元に戻せません。原本も消えます。",
        f"{'この写真' if count == 1 else 'これらの写真'}を購入済みの注文は{orders}件です。"
        + ("購入した人もダウンロードできなくなり、期限内の注文は「要対応」に入ります。返金するかを決めてください。" if orders else ""),
        "公開をやめるだけなら「非公開にする」を使ってください。購入済みの人は、そのままダウンロードできます。",
    ]


@admin.register(Photo)
class PhotoAdmin(OperatorAdmin):
    change_form_template = "backoffice/photo_detail.html"
    list_display = ["image", "number_tag", "album_name", "processing", "visibility_text", "taken_at"]
    list_display_links = ["image", "number_tag"]
    list_filter = [
        ("event", admin.RelatedOnlyFieldListFilter), AlbumFilter, "processing_status", VisibilityFilter,
    ]
    list_select_related = ["album", "event"]
    search_fields = ["number"]
    search_help_text = "写真番号。続けて探す時は空白で区切る（例: 0012 0015）"
    actions = ["publish_selected", "hide_selected", "requeue_selected", "delete_selected_photos"]
    operation_order = ["publish", "hide", "requeue", "original", "delete_photo"]
    list_link = ("写真を送る", "backoffice_upload")
    fields = [
        "event", "album", "processing", "visibility_text", "original_filename", "size", "taken_at",
        "created_at", "deleted_at",
    ]
    readonly_fields = fields

    def get_search_results(self, request, queryset, search_term):
        words = search_term.replace("、", " ").replace(",", " ").split()
        numbers = [int(w) for w in words if w.isdecimal() and int(w) < 2**31]
        if not words:
            return queryset, False
        return queryset.filter(number__in=numbers), False

    @admin.display(description="見本")
    def image(self, photo):
        return photo_image(photo)

    @admin.display(description="番号", ordering="number")
    def number_tag(self, photo):
        return tag(photo.tag)

    @admin.display(description="アルバム", ordering="album__name")
    def album_name(self, photo):
        return str(photo.album)

    @admin.display(description="処理", ordering="processing_status")
    def processing(self, photo):
        text = photo.get_processing_status_display()
        return f"{text}: {photo.error_message}" if photo.error_code else text

    @admin.display(description="公開", ordering="visibility")
    def visibility_text(self, photo):
        return photo.get_visibility_display()

    @admin.display(description="大きさ")
    def size(self, photo):
        mb = f"{photo.byte_size / 1024 / 1024:.1f}MB"
        return f"{photo.width}×{photo.height}、原本{mb}" if photo.width else f"原本{mb}"

    def detail_context(self, request, photo):
        return {
            "image": photo_image(photo, "preview"),
            "orders": active_items_with_photo(photo, statuses=("paid", "refund_pending")).distinct(),
            "requests": photo.deletion_requests.all(),
        }

    def _set_visible(self, request, photo, visible):
        workflows.set_visibility(photo, visible)
        record(request, "photo_published" if visible else "photo_hidden", photo)

    @operation("公開する", when=lambda p: p.processing_status == "ready" and p.visibility == "hidden")
    def publish(self, request, photo, data):
        self._set_visible(request, photo, True)
        return "公開しました。"

    @operation("非公開にする", when=lambda p: p.visibility == "visible")
    def hide(self, request, photo, data):
        self._set_visible(request, photo, False)
        return "非公開にしました。購入済みの人は、そのままダウンロードできます。"

    def _requeue(self, request, photo):
        # 処理中・処理待ちの写真を選んだ時に「できた」と数えない
        if photo.processing_status not in ("failed", "ready"):
            raise OperationError("再処理できるのは、失敗した写真と処理済みの写真だけです")
        requeue_photo(photo)
        record(request, "photo_requeued", photo)

    @operation(
        "見本を作り直す", when=lambda p: p.visibility == "hidden" and p.processing_status in ("failed", "ready")
    )
    def requeue(self, request, photo, data):
        self._requeue(request, photo)
        return "処理をやり直します。終わるまで少し待ってから、読み込み直してください。"

    @operation("原本を見る", when=lambda p: bool(p.original_key) and p.visibility != "deleted", new_tab=True)
    def original(self, request, photo, data):
        """透かしのない原本。見たことを記録に残す。"""
        record(request, "photo_original_viewed", photo)
        return HttpResponseRedirect(storage.signed_get_url(photo.original_key), status=303)

    def _delete(self, request, photo):
        workflows.delete_photo(photo)
        record(request, "photo_deleted", photo)

    @operation(
        "削除する", danger=True, when=lambda p: p.visibility != "deleted", confirm=lambda p: delete_lines([p], 1)
    )
    def delete_photo(self, request, photo, data):
        self._delete(request, photo)
        return "写真を削除しました。"

    # まとめて操作

    @admin.action(description="公開する")
    def publish_selected(self, request, queryset):
        rows = queryset.filter(processing_status="ready", visibility="hidden")
        self._each_of(request, queryset, rows, lambda p: self._set_visible(request, p, True), "公開しました")

    @admin.action(description="非公開にする")
    def hide_selected(self, request, queryset):
        rows = queryset.filter(visibility="visible")
        self._each_of(request, queryset, rows, lambda p: self._set_visible(request, p, False), "非公開にしました")

    @admin.action(description="見本を作り直す（非公開か失敗した写真だけ）")
    def requeue_selected(self, request, queryset):
        rows = queryset.filter(visibility="hidden", processing_status__in=["failed", "ready"])
        self._each_of(request, queryset, rows, lambda p: self._requeue(request, p), "再処理に回しました")

    @admin.action(description="削除する（元に戻せません）")
    def delete_selected_photos(self, request, queryset):
        rows = queryset.exclude(visibility="deleted")
        if request.POST.get("confirmed"):
            return self._each_of(request, queryset, rows, lambda p: self._delete(request, p), "削除しました")
        count = rows.count()
        if not count:
            return messages.warning(request, "選んだ写真は、すべて削除済みです。")
        return self.confirm_selected(
            request, rows, action="delete_selected_photos", title=f"写真{count}枚の削除", label=f"{count}枚を削除する",
            lines=delete_lines(rows, count),
        )

    def _each_of(self, request, queryset, rows, run, done):
        """対象外の写真を先に除き、できなかった数に入れる。"""
        rows = list(rows.order_by("pk"))
        self.each(request, rows, run, done, skipped=queryset.count() - len(rows))


# --- A09 価格表と商品 ---

class ProductFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        rows = [f.cleaned_data for f in self.forms if getattr(f, "cleaned_data", None)]
        if sum(bool(r.get("is_active")) and not r.get("DELETE") for r in rows) > 1:
            raise forms.ValidationError("販売中の商品は1つだけにしてください")

    def save(self, commit=True):
        """販売中を入れ替える時に「1つだけ」の制約に当たらないよう、先に全部止めてから保存する。"""
        if commit and self.instance.pk:
            self.instance.products.update(is_active=False)
            for form in self.initial_forms:
                if form.instance.pk and not form.has_changed():
                    form.save()
        return super().save(commit)


class ProductInline(OperatorPermission, admin.TabularInline):
    model = Product
    formset = ProductFormSet
    fields = ["name", "price", "is_active"]
    extra = 0
    min_num = 1
    can_add = can_change = can_delete = True


@admin.register(PriceList)
class PriceListAdmin(OperatorAdmin):
    can_add = can_change = True
    inlines = [ProductInline]
    list_display = ["name", "current", "events"]
    search_fields = ["name"]
    fieldsets = [(None, {"fields": ["name"], "description":
        "価格を変えると、この価格表を使う販売中のイベントにもすぐ反映されます。すでに受けた注文の金額は変わりません。"}
    )]

    @admin.display(description="販売中の商品")
    def current(self, prices):
        product = prices.products.filter(is_active=True).first()
        return str(product) if product else "なし（このままでは販売を始められません）"

    @admin.display(description="使っているイベント")
    def events(self, prices):
        return "、".join(prices.event_set.values_list("name", flat=True)[:5]) or "なし"


# --- A12 削除依頼 ---

@admin.register(DeletionRequest)
class DeletionRequestAdmin(OperatorAdmin):
    change_form_template = "backoffice/request_detail.html"
    list_display = ["received", "image", "photo_tag", "place", "summary", "status"]
    list_display_links = ["received", "photo_tag"]
    list_filter = ["status", "created_at"]
    list_select_related = ["photo__album__event"]
    operation_order = ["hide_photo", "delete_photo", "close_only", "reject"]
    fields = ["received", "photo_tag", "place", "reason", "contact", "status", "handled_by", "handled_at"]
    readonly_fields = fields

    def object_title(self, req):
        return f"削除依頼（写真 {req.photo.tag}）"

    @admin.display(description="受付", ordering="created_at")
    def received(self, req):
        return f"{timezone.localtime(req.created_at):%Y/%m/%d %H:%M}"

    @admin.display(description="見本")
    def image(self, req):
        return photo_image(req.photo)

    @admin.display(description="番号")
    def photo_tag(self, req):
        return tag(req.photo.tag)

    @admin.display(description="アルバム")
    def place(self, req):
        return str(req.photo.album)

    @admin.display(description="理由")
    def summary(self, req):
        return req.reason[:40] + ("…" if len(req.reason) > 40 else "")

    def detail_context(self, request, req):
        return {
            "photo": req.photo, "image": photo_image(req.photo, "preview"),
            "photo_url": link("admin:catalog_photo_change", req.photo_id),
            "orders": active_items_with_photo(req.photo, statuses=("paid", "refund_pending")).distinct(),
        }

    def _close(self, request, req, status, how):
        workflows.close_deletion_request(req, status, request.user)
        record(request, "deletion_request_closed", req, result=status, how=how)

    @operation(
        "写真を非公開にして対応済みにする",
        when=lambda r: r.status == "received" and r.photo.visibility != "deleted",
    )
    def hide_photo(self, request, req, data):
        workflows.set_visibility(req.photo, False)
        record(request, "photo_hidden", req.photo)
        self._close(request, req, "done", "hidden")
        return "写真を非公開にして、対応済みにしました。"

    @operation(
        "写真を削除して対応済みにする", danger=True,
        when=lambda r: r.status == "received" and r.photo.visibility != "deleted",
        confirm=lambda r: delete_lines([r.photo], 1),
    )
    def delete_photo(self, request, req, data):
        workflows.delete_photo(req.photo)
        record(request, "photo_deleted", req.photo)
        self._close(request, req, "done", "deleted")
        return "写真を削除して、対応済みにしました。"

    @operation("対応済みにする", when=lambda r: r.status == "received" and r.photo.visibility == "deleted")
    def close_only(self, request, req, data):
        self._close(request, req, "done", "already_deleted")
        return "対応済みにしました。"

    @operation("却下する", when=lambda r: r.status == "received", danger=True, confirm=lambda r: [
        "写真は今のまま変わりません。", "依頼した人には自動で連絡しません。返事が必要な時は、連絡先へ直接お知らせください。",
    ])
    def reject(self, request, req, data):
        self._close(request, req, "rejected", "")
        return "却下しました。"
