"""Stripeからの通知・メール・ジョブ（A13）と操作記録（A16）。どれも中身は変えられない。"""

from django.apps import apps
from django.contrib import admin
from django.contrib.admin.views.main import ChangeList
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from procrastinate.contrib.django.models import ProcrastinateJob

from photosales.core.models import AuditLog
from photosales.ordering.models import EmailMessage, Order
from photosales.ordering.services import NOT_SENT
from photosales.ordering.tasks import send_email
from photosales.payment.models import WebhookEvent
from photosales.payment.tasks import process_webhook

from .filters import ChoiceFilter, RelatedFilter
from .names import JOBS, error_text, find_targets, job_name, webhook_name
from .operations import OperationError, OperatorAdmin, link, operation, record


def can_retry(obj):
    """わざと送らなかったメールは、失敗ではないのでやり直さない。"""
    return obj.status == "failed" and not (getattr(obj, "last_error", "") or "").startswith(NOT_SENT)


class RetryAdmin(OperatorAdmin):
    """失敗したものだけを、やり直しの列に戻す。"""

    actions = ["retry_selected"]

    @admin.display(description="エラー")
    def error(self, obj):
        return error_text(obj.last_error)

    @admin.display(description="エラーの記録（調べる人向け）")
    def error_record(self, obj):
        return obj.last_error or ""

    def _retry(self, request, obj):
        # 自動のやり直しや、別の人の操作と重ならないよう、ロックして状態を確かめる
        obj = self.model.objects.select_for_update().get(pk=obj.pk)
        if not can_retry(obj):
            raise OperationError("失敗したものだけ、やり直せます")
        self.requeue(obj)
        record(request, f"{self.opts.model_name}_retried", obj)

    @operation("やり直す", when=can_retry)
    def retry(self, request, obj, data):
        self._retry(request, obj)
        return "やり直しに回しました。少し待ってから、読み込み直してください。"

    @admin.action(description="失敗したものをやり直す")
    def retry_selected(self, request, queryset):
        self.each(request, queryset.order_by("pk"), lambda obj: self._retry(request, obj), "やり直しに回しました")


class WebhookTypeFilter(ChoiceFilter):
    title, parameter_name = "種類", "type"

    def lookups(self, request, model_admin):
        used = WebhookEvent.objects.order_by("type").values_list("type", flat=True).distinct()
        return [(kind, webhook_name(kind)) for kind in used]

    def rows(self, queryset, value):
        return queryset.filter(type=value)


@admin.register(WebhookEvent)
class WebhookEventAdmin(RetryAdmin):
    list_display = ["created_at", "type_name", "object_id", "status", "attempts", "error"]
    list_filter = ["status", WebhookTypeFilter, "created_at"]
    search_fields = ["provider_event_id", "object_id"]
    search_help_text = "Stripeの通知IDか対象のID"
    list_intro = "Stripeから届いた支払いや返金の知らせです。失敗したものは自動でもやり直します。"
    fields = [
        "type_name", "type_code", "provider_event_id", "object_id", "livemode", "status", "attempts", "error",
        "error_record", "created_at", "processed_at",
    ]
    readonly_fields = fields

    @admin.display(description="種類", ordering="type")
    def type_name(self, event):
        return webhook_name(event.type)

    @admin.display(description="Stripeでの種類の名前")
    def type_code(self, event):
        return event.type

    def object_title(self, event):
        return f"Stripeからの通知 {webhook_name(event.type)}"

    def requeue(self, event):
        event.status = "received"
        event.save()
        process_webhook.defer(event_id=event.pk)


class MailStatusFilter(ChoiceFilter):
    title, parameter_name = "状態", "status"

    def lookups(self, request, model_admin):
        return [*EmailMessage.STATUSES, ("skipped", SKIPPED)]

    def rows(self, queryset, value):
        skipped = Q(status="failed", last_error__startswith=NOT_SENT)
        if value == "skipped":
            return queryset.filter(skipped)
        return queryset.filter(status=value).exclude(skipped)


SKIPPED = "送らなかった"


@admin.register(EmailMessage)
class EmailMessageAdmin(RetryAdmin):
    list_display = ["created_at", "kind", "order", "to_email", "state", "attempts", "error"]
    list_filter = [MailStatusFilter, "kind", "created_at"]
    list_select_related = ["order"]
    search_fields = ["order__number", "to_email"]
    search_help_text = "注文番号か宛先"
    list_intro = "「送信済み」は送信サーバーが受け取ったことを示します。相手に届いたかどうかは分かりません。"
    fields = ["kind", "order_link", "to_email", "state", "attempts", "error", "error_record", "created_at", "updated_at"]
    readonly_fields = fields

    @admin.display(description="状態", ordering="status")
    def state(self, message):
        return SKIPPED if message.status == "failed" and not can_retry(message) else message.get_status_display()

    @admin.display(description="注文")
    def order_link(self, message):
        if not message.order_id:
            return "なし"
        return format_html('<a href="{}">{}</a>', link("admin:ordering_order_change", message.order_id), message.order)

    def object_title(self, message):
        return f"メール {message.get_kind_display()}"

    def requeue(self, message):
        message.status = "queued"
        message.save()
        send_email.defer(message_id=message.pk)


# ジョブに渡す値: 対象の種類
JOB_ARGS = {
    "photo_id": "photo", "message_id": "emailmessage", "event_id": "webhookevent", "order_id": "order",
    "album_id": "album",
}


def _target_html(text, url):
    return format_html('<a href="{}">{}</a>', url, text) if url else text


JOB_STATUS = {
    "todo": "待ち", "doing": "実行中", "succeeded": "完了", "failed": "失敗", "cancelled": "取消", "aborted": "中止",
}


EVENT_NAMES = {
    "deferred": "登録", "started": "開始", "deferred_for_retry": "やり直し待ち", "failed": "失敗", "succeeded": "完了",
    "cancelled": "取消", "scheduled": "予定",
}


class JobStatusFilter(ChoiceFilter):
    title, parameter_name = "状態", "status"

    def lookups(self, request, model_admin):
        return JOB_STATUS.items()

    def rows(self, queryset, value):
        return queryset.filter(status=value)


class JobNameFilter(ChoiceFilter):
    title, parameter_name = "種類", "task_name"

    def lookups(self, request, model_admin):
        return JOBS.items()

    def rows(self, queryset, value):
        return queryset.filter(task_name=value)


@admin.register(ProcrastinateJob)
class JobAdmin(RetryAdmin):
    list_display = ["number", "name", "state", "tries", "scheduled"]
    list_filter = [JobStatusFilter, JobNameFilter]
    ordering = ["-id"]
    list_intro = "画像の処理やメールの送信など、裏側で順番に行う仕事です。「待ち」が減らない時は、ワーカーが動いているか確かめてください。"
    fields = ["number", "name", "state", "tries", "scheduled", "arguments", "events"]
    readonly_fields = fields

    @admin.display(description="種類", ordering="task_name")
    def name(self, job):
        return job_name(job.task_name)

    @admin.display(description="状態", ordering="status")
    def state(self, job):
        return JOB_STATUS.get(job.status, job.status)

    @admin.display(description="経過")
    def events(self, job):
        rows = job.procrastinateevent_set.order_by("at").values_list("at", "type")
        return format_html_join("", "<div>{} {}</div>", ((f"{timezone.localtime(at):%m/%d %H:%M:%S}", EVENT_NAMES.get(t, t)) for at, t in rows))

    @admin.display(description="番号", ordering="id")
    def number(self, job):
        return job.pk

    @admin.display(description="試した回数", ordering="attempts")
    def tries(self, job):
        return job.attempts

    @admin.display(description="次に動く日時", ordering="scheduled_at")
    def scheduled(self, job):
        return f"{timezone.localtime(job.scheduled_at):%Y/%m/%d %H:%M}" if job.scheduled_at else "すぐ"

    @admin.display(description="対象")
    def arguments(self, job):
        pairs = [(JOB_ARGS[k], str(v)) for k, v in job.args.items() if k in JOB_ARGS]
        if not pairs:
            return "なし（全体が対象）"
        found = find_targets(pairs)
        return format_html_join("、", "{}", ((_target_html(*found[p]),) for p in pairs))

    def object_title(self, job):
        return f"ジョブ {job.pk} {self.name(job)}"

    def requeue(self, job):
        manager = apps.get_app_config("procrastinate").app.job_manager
        try:
            manager.retry_job_by_id(job.pk, timezone.now())
        except IntegrityError as exc:
            raise OperationError("同じ仕事がすでに待っています") from exc


# --- A16 操作記録 ---

ACTIONS = {
    "login": "ログイン", "mfa_enabled": "二要素認証の登録", "mfa_disabled": "二要素認証の解除",
    "recovery_codes_generated": "復旧コードの作り直し",
    "event_added": "イベントの作成", "event_changed": "イベントの変更", "event_status_changed": "販売の状態の変更",
    "event_purged": "保存期限による写真の削除",
    "photos_upload_started": "写真の送信", "photos_published": "写真の公開（まとめて）",
    "photos_requeued": "写真の再処理（まとめて）", "photo_published": "写真の公開", "photo_hidden": "写真の非公開",
    "photo_requeued": "写真の再処理", "photo_deleted": "写真の削除", "photo_original_viewed": "原本の表示",
    "deletion_request_closed": "削除依頼への対応",
    "pricelist_added": "価格表の作成", "pricelist_changed": "価格表の変更",
    "access_codes_issued": "コードの発行", "access_code_revoked": "コードの失効",
    "access_code_reissued": "コードの再発行", "accesscode_changed": "コードの用途・期限の変更",
    "order_link_resent": "注文リンクの再送", "order_email_corrected": "注文の宛先の訂正",
    "order_downloads_extended": "ダウンロードの延長", "order_downloads_held": "ダウンロードの停止",
    "order_downloads_released": "ダウンロードの再開", "order_attention_resolved": "要対応の解消",
    "webhookevent_retried": "Stripeの通知のやり直し", "emailmessage_retried": "メールのやり直し",
    "procrastinatejob_retried": "ジョブのやり直し", "sitesettings_changed": "サイト設定の変更",
    "user_added": "運営者の追加", "user_changed": "運営者の変更", "user_stopped": "運営者の停止",
    "user_restarted": "運営者の停止の解除", "user_mfa_reset": "二要素認証のリセット",
    "user_password_set": "運営者のパスワードの設定", "download": "写真のダウンロード",
}
DETAIL = {
    "count": "件数", "first": "最初の番号", "last": "最後の番号", "numbers": "番号", "fields": "変えた項目",
    "before": "前", "after": "後", "days": "日数", "reset_count": "回数を戻した", "reason": "理由", "result": "結果",
    "how": "方法", "label": "用途", "albums": "アルバム", "code_ids": "管理番号", "new_id": "新しいコードの管理番号",
}
VALUES = {
    "draft": "準備中", "published": "販売中", "closed": "販売終了", "done": "対応済み", "rejected": "却下",
    "hidden": "非公開", "deleted": "削除", "already_deleted": "削除済みだった",
    **dict(Order.ATTENTION), True: "はい", False: "いいえ",
}


def action_text(action):
    return ACTIONS.get(action, f"そのほか（{action}）")


class ActionFilter(ChoiceFilter):
    title, parameter_name = "操作", "action"

    def lookups(self, request, model_admin):
        used = AuditLog.objects.order_by("action").values_list("action", flat=True).distinct()
        return sorted(((a, action_text(a)) for a in used), key=lambda row: row[1])

    def rows(self, queryset, value):
        return queryset.filter(action=value)


class AuditChangeList(ChangeList):
    """1ページ分の対象の名前を、まとめて読む。"""

    def get_results(self, request):
        super().get_results(request)
        self.result_list = list(self.result_list)
        name_targets(self.result_list)


def name_targets(rows):
    pairs = [(r.target_type, r.target_id) for r in rows]
    pairs += [("album", i) for r in rows for i in r.detail.get("albums") or []]
    found = find_targets(pairs)
    for r in rows:
        r.names = found


@admin.register(AuditLog)
class AuditLogAdmin(OperatorAdmin):
    list_display = ["created_at", "actor", "action_name", "target", "summary", "ip"]
    list_filter = [
        "created_at", ActionFilter, "actor_type", ("actor_user", RelatedFilter),
    ]
    list_select_related = ["actor_user"]
    date_hierarchy = "created_at"
    search_fields = ["actor_user__email", "actor_user__display_name"]
    search_help_text = "操作者の名前かメールアドレス"
    list_intro = "記録は変更も削除もできません。"
    fields = ["created_at", "actor", "action_name", "target", "summary", "ip"]
    readonly_fields = fields

    def object_title(self, row):
        return f"操作記録 {self.action_name(row)}"

    def lookup_allowed(self, lookup, value, request):
        """各画面の「履歴」から、対象で絞り込んで開く。"""
        return lookup in ("target_type", "target_id") or super().lookup_allowed(lookup, value, request)

    def showing(self, request, changelist):
        kind, pk = request.GET.get("target_type"), request.GET.get("target_id")
        target = [("対象", find_targets([(kind, pk)])[kind, pk][0])] if kind and pk else []
        return target + super().showing(request, changelist)

    @admin.display(description="操作者")
    def actor(self, row):
        return str(row.actor_user) if row.actor_user else row.get_actor_type_display()

    @admin.display(description="操作", ordering="action")
    def action_name(self, row):
        return action_text(row.action)

    def get_changelist(self, request, **kwargs):
        return AuditChangeList

    def _name(self, row, kind, pk):
        if not hasattr(row, "names"):
            name_targets([row])
        return row.names[kind, str(pk)]

    @admin.display(description="対象")
    def target(self, row):
        return _target_html(*self._name(row, row.target_type, row.target_id))

    @admin.display(description="内容")
    def summary(self, row):
        def text(key, value):
            if key == "albums":
                value = [self._name(row, "album", i)[0].removeprefix("アルバム ") for i in value]
            if isinstance(value, list):
                return "、".join(map(str, value[:10])) + (f" ほか{len(value) - 10}件" if len(value) > 10 else "")
            return VALUES.get(value, value) if isinstance(value, (str, bool)) else value

        # JSONBは鍵の順を保たないので、DETAILの順にそろえる
        keys = [*(k for k in DETAIL if k in row.detail), *(k for k in row.detail if k not in DETAIL)]
        shown = ((DETAIL.get(k, k), text(k, row.detail[k])) for k in keys if row.detail[k] not in ("", None, []))
        return "、".join(f"{k}: {v}" for k, v in shown)
