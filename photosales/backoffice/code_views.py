"""A08 コードの発行と印刷。コード本体は、発行したPOSTの応答にだけ書く。"""

import secrets
from datetime import datetime, time

import segno
from django import forms
from django.conf import settings
from django.contrib import admin
from django.db import transaction
from django.shortcuts import render
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from photosales.access.services import format_code, issue_code
from photosales.catalog.models import Album, Event
from photosales.core import audit

from .access import operator_required
from .admin_codes import number_ranges
from .dates import DATE_HINT, DateField

MAX_CODES = 200
PER_SHEET = 8  # A4に2列×4段
NONCES = "code_issue"  # 1回限りの番号。コードは入れない


def _events():
    """コードを使う見込みのあるイベント。終わったイベントは除く。"""
    return Event.objects.filter(status__in=["draft", "published"], sales_end_at__gt=timezone.now())


class IssueForm(forms.Form):
    albums = forms.ModelMultipleChoiceField(
        Album.objects.none(), label="見られるアルバム", widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "アルバムを1つ以上選んでください"},
    )
    count = forms.IntegerField(
        label="枚数", min_value=1, max_value=MAX_CODES, initial=PER_SHEET,
        help_text=f"1枚に1つ、別々のコードを作ります。{MAX_CODES}枚まで。",
    )
    label = forms.CharField(
        label="用途の名前", max_length=100, required=False,
        help_text="一覧で見分けるための名前です。紙には印刷しません。「A組配布分」など。個人名は入れないでください。",
    )
    expires_on = DateField(
        label="コードの期限（任意）", required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text=f"この日の終わりまで使えます。空なら販売終了まで。{DATE_HINT}",
    )

    def __init__(self, event, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["albums"].queryset = event.albums.all()
        self.fields["albums"].label_from_instance = lambda album: album.name

    def clean_expires_on(self):
        day = self.cleaned_data["expires_on"]
        if day is None:
            return None
        if day < timezone.localdate():
            raise forms.ValidationError("今日より後の日にしてください")
        return timezone.make_aware(datetime.combine(day, time(23, 59, 59)))


def _new_nonce(request):
    nonce = secrets.token_urlsafe(16)
    # 複数のタブで開けるよう、新しい方から10個を残す
    request.session[NONCES] = [*request.session.get(NONCES, []), nonce][-10:]
    return nonce


def _use_nonce(request, nonce):
    """初めての発行ならTrue。イベントの行をロックしてから呼ぶ（同時に2回押されても1回だけ通す）。"""
    fresh = type(request.session)(request.session.session_key).get(NONCES, [])
    if nonce not in fresh:
        return False
    request.session[NONCES] = [n for n in fresh if n != nonce]
    request.session.save()
    return True


def _album_names(albums):
    """紙に収まる長さにする。"""
    names = [a.name for a in albums]
    shown = names[:1]
    for name in names[1:]:
        if len("・".join([*shown, name])) > 26:
            break
        shown.append(name)
    rest = len(names) - len(shown)
    return "・".join(shown) + (f" ほか{rest}件" if rest else "")


@sensitive_variables()
def _slip(row, plain):
    qr = segno.make(f"{settings.SITE_URL}/#{plain}", error="m", micro=False)
    # 大きさはCSSで決める。style属性はCSPで動かないので付けない
    svg = qr.svg_inline(omitsize=True, border=4, dark="#000", light="#fff")
    return {"number": row.pk, "code": format_code(plain), "qr": mark_safe(svg)}  # segnoが作った図形だけ


@operator_required
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def issue(request):
    asked = (request.POST if request.method == "POST" else request.GET).get("event", "")
    events = list(_events())
    event = next((e for e in events if str(e.pk) == asked), None)
    context = {
        **admin.site.each_context(request), "title": "コードの発行と印刷", "events": events, "event": event,
        "not_found": bool(asked) and event is None,
    }
    if event is None:
        return render(request, "backoffice/code_issue.html", context)

    form = IssueForm(event, request.POST if request.method == "POST" else None, initial={
        "albums": [a for a in request.GET.getlist("album")],
    })
    if request.method == "GET" or not form.is_valid():
        nonce = _new_nonce(request) if request.method == "GET" else request.POST.get("nonce", "")
        context |= {"form": form, "nonce": nonce, "has_albums": event.albums.exists()}
        return render(request, "backoffice/code_issue.html", context, status=200 if request.method == "GET" else 422)

    data = form.cleaned_data
    albums = list(data["albums"])
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event.pk)
        first = _use_nonce(request, request.POST.get("nonce", ""))
        if first:
            issued = [
                issue_code(event, albums, label=data["label"], expires_at=data["expires_on"])
                for _ in range(data["count"])
            ]
            audit.record(
                "access_codes_issued", event, request=request, actor="operator",
                detail={
                    "count": len(issued), "label": data["label"], "albums": [str(a.pk) for a in albums],
                    "code_ids": [row.pk for row, _ in issued],
                },
            )
    if not first:
        return render(request, "backoffice/code_already.html", context, status=409)
    slips = [_slip(row, plain) for row, plain in issued]
    ends = event.sales_end_at
    context |= {
        "title": "配布用紙の印刷", "label": data["label"], "count": len(slips),
        "numbers": number_ranges(row.pk for row, _ in issued),
        "sheets": [slips[i:i + PER_SHEET] for i in range(0, len(slips), PER_SHEET)],
        "album_names": _album_names(albums), "address": settings.SITE_URL.split("://")[-1],
        # コードの期限が先に来る時は、そちらを紙に書く
        "expires_at": data["expires_on"] if data["expires_on"] and data["expires_on"] < ends else None,
    }
    return render(request, "backoffice/code_print.html", context)
