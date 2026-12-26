"""内部の値を、運営者に見せる言葉に直す（A13・A16）。"""

from django.apps import apps
from django.core.exceptions import ValidationError

from photosales.access.models import AccessCode
from photosales.accounts.models import User
from photosales.catalog.models import Album, DeletionRequest, Event, Photo, PriceList
from photosales.core.models import SiteSettings
from photosales.ordering.models import EmailMessage, Order, OrderItem
from photosales.ordering.services import NOT_SENT
from photosales.payment.models import WebhookEvent

from .operations import link

# --- ジョブ ---

JOBS = {
    "process_photo": "写真の処理", "purge_photo_files": "削除した写真のファイルの消去", "send_email": "メールの送信",
    "process_webhook": "Stripeからの通知の処理", "reconcile_open_payments": "支払いの照合（定期）",
    "requeue_stalled_jobs": "途中で止まったジョブのやり直し（定期）",
    "requeue_stuck_photos": "止まった写真の処理のやり直し（定期）",
    "discard_unsent_photos": "送信が終わらなかった写真の取り消し（定期）",
    "close_ended_events": "販売終了を過ぎたイベントの終了（定期）",
    "purge_expired_events": "保存期限を過ぎたイベントの写真の削除（定期）",
    "reconcile_reversals": "返金と異議申立ての照合（定期）", "check_storage_usage": "保存先の容量の確認（定期）",
    "purge_old_records": "古い記録の削除（定期）",
    "procrastinate.builtin_tasks.remove_old_jobs": "終わったジョブの記録の削除",
    "builtin:procrastinate.builtin_tasks.remove_old_jobs": "終わったジョブの記録の削除",
}


def job_name(task):
    return JOBS.get(task, f"そのほかの処理（{task}）")


# --- エラー。種類の名前（例外のクラス名）から、理由と次にすることを出す ---

NETWORK = "通信できませんでした。しばらく待ってから、やり直してください"
ERRORS = {
    **dict.fromkeys([
        "Timeout", "TimeoutError", "ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
        "APIConnectionError", "gaierror", "OSError", "SMTPConnectError", "SMTPServerDisconnected",
        "EndpointConnectionError", "RemoteDisconnected",
    ], NETWORK),
    "APIError": "Stripeの側で問題が起きました。しばらく待ってから、やり直してください",
    "RateLimitError": "Stripeへの問い合わせが多すぎました。しばらく待ってから、やり直してください",
    "AuthenticationError": "Stripeの鍵が正しくありません。サーバーの設定を確かめてください",
    "PermissionError": "許可がありません。サーバーの設定を確かめてください",
    "InvalidRequestError": "Stripeに対象が見つかりません。Stripeの画面で確かめてください",
    "UnknownPayment": "この通知に合う注文がありません。ほかのサービスの支払いなら、対応はいりません",
    "ConcurrentSync": "同じ注文の通知が重なりました。やり直してください",
    "SMTPAuthenticationError": "送信サーバーにログインできません。メールの設定を確かめてください",
    "SMTPRecipientsRefused": "宛先が断られました。メールアドレスが正しいか確かめてください",
    "SMTPSenderRefused": "差出人が断られました。メールの設定を確かめてください",
    "SMTPDataError": "送信サーバーに断られました。しばらく待ってから、やり直してください",
}


def error_text(raw):
    if not raw or raw.startswith(NOT_SENT):  # わざと送らなかった理由は、初めから日本語
        return raw or ""
    kind = raw.split(":")[0].strip().rsplit(".", 1)[-1]
    return ERRORS.get(kind, "処理の途中で問題が起きました。やり直しても続く時は、サーバーの管理者に知らせてください")


# --- Stripeからの通知の種類 ---

WEBHOOKS = {
    "checkout.session.completed": "支払いの完了", "checkout.session.expired": "支払い画面の期限切れ",
    "checkout.session.async_payment_succeeded": "後払いの完了", "checkout.session.async_payment_failed": "後払いの失敗",
    "refund.created": "返金の開始", "refund.updated": "返金の更新", "refund.failed": "返金の失敗",
    "charge.refunded": "返金の完了", "charge.refund.updated": "返金の更新",
    "charge.dispute.created": "異議申立ての開始", "charge.dispute.updated": "異議申立ての更新",
    "charge.dispute.closed": "異議申立ての終了", "charge.dispute.funds_withdrawn": "異議申立てによる引き落とし",
    "charge.dispute.funds_reinstated": "異議申立ての入金の戻り",
}


def webhook_name(kind):
    return WEBHOOKS.get(kind, f"そのほか（{kind}）")


# --- 操作記録とジョブの対象 ---

def code_name(code):
    return f"コード 管理番号{code.pk}" + (f"（{code.label}）" if code.label else "")


def _change(name, pk):
    return link(f"admin:{name}_change", pk)


# 種類の名前: (モデル, 一緒に読む物, 表示, URL)
TARGETS = {
    "event": (Event, [], lambda o: f"イベント {o.name}", lambda o: _change("catalog_event", o.pk)),
    "album": (Album, ["event"], lambda o: f"アルバム {o}", lambda o: _change("catalog_event", o.event_id)),
    "photo": (Photo, ["event"], lambda o: f"写真 {o.tag}（{o.event.name}）", lambda o: _change("catalog_photo", o.pk)),
    "deletionrequest": (
        DeletionRequest, ["photo__event"], lambda o: f"削除依頼（写真 {o.photo.tag}、{o.photo.event.name}）",
        lambda o: _change("catalog_deletionrequest", o.pk),
    ),
    "pricelist": (PriceList, [], lambda o: f"価格表 {o.name}", lambda o: _change("catalog_pricelist", o.pk)),
    "accesscode": (AccessCode, [], code_name, lambda o: _change("access_accesscode", o.pk)),
    "order": (Order, [], lambda o: f"注文 {o.number}", lambda o: _change("ordering_order", o.pk)),
    "orderitem": (
        OrderItem, ["order"], lambda o: f"注文 {o.order.number} の写真 {o.tag}",
        lambda o: _change("ordering_order", o.order_id),
    ),
    "emailmessage": (
        EmailMessage, ["order"], lambda o: f"メール {o.get_kind_display()}" + (f"（注文 {o.order.number}）" if o.order else ""),
        lambda o: _change("ordering_emailmessage", o.pk),
    ),
    "webhookevent": (
        WebhookEvent, [], lambda o: f"Stripeからの通知 {webhook_name(o.type)}",
        lambda o: _change("payment_webhookevent", o.pk),
    ),
    "user": (User, [], lambda o: f"運営者 {o}", lambda o: _change("accounts_user", o.pk)),
    "sitesettings": (SiteSettings, [], lambda o: "サイト設定", lambda o: _change("core_sitesettings", o.pk)),
}


def _spec(kind):
    if kind == "procrastinatejob":
        model = apps.get_model("procrastinate", "ProcrastinateJob")
        return model, [], lambda o: f"ジョブ {o.pk} {job_name(o.task_name)}", (
            lambda o: _change("procrastinate_procrastinatejob", o.pk))
    return TARGETS.get(kind)


def find_targets(pairs):
    """{(種類, ID): (表示, URL)}。種類ごとに1回だけ読む。もう無い物も、IDではなく文で示す。"""
    wanted = {}
    for kind, pk in pairs:
        wanted.setdefault(kind, set()).add(str(pk))
    result = {}
    for kind, ids in wanted.items():
        spec = _spec(kind)
        found = {}
        if spec:
            model, related, text, url = spec
            clean = [i for i in ids if _valid(model, i)]
            rows = model._default_manager.filter(pk__in=clean)
            for o in rows.select_related(*related) if related else rows:
                found[str(o.pk)] = (text(o), url(o))
        name = spec[0]._meta.verbose_name if spec else "そのほか"
        for i in ids:
            result[kind, i] = found.get(i, (f"{name}（今はありません）", None))
    return result


def _valid(model, value):
    try:
        model._meta.pk.to_python(value)
    except ValidationError:
        return False
    return True
