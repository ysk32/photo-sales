"""運営者アカウント（A15）。追加、停止、二要素のリセット、パスワードの設定。"""

from allauth.mfa.models import Authenticator
from django import forms
from django.contrib import admin
from django.contrib.auth import password_validation
from django.db.models import Exists, OuterRef

from photosales.accounts.models import User

from .operations import OperationError, OperationForm, OperatorAdmin, link, operation, record


class PasswordFields(forms.Form):
    """パスワードを2回入力する。"""

    password1 = forms.CharField(
        label="パスワード", strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="12文字以上。本人に伝え、ログイン後に変えてもらってください。",
    )
    password2 = forms.CharField(
        label="パスワード（確認）", strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def check_passwords(self, user):
        first, second = self.cleaned_data.get("password1"), self.cleaned_data.get("password2")
        if first and second and first != second:
            self.add_error("password2", "2つのパスワードが違います")
        elif first:
            try:
                password_validation.validate_password(first, user)
            except forms.ValidationError as exc:
                self.add_error("password1", exc)


class PasswordForm(PasswordFields, OperationForm):
    def clean(self):
        super().clean()
        self.check_passwords(self.obj)
        return self.cleaned_data


class UserForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["email", "display_name"]

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("このメールアドレスの運営者は、すでにいます")
        return email


class AddUserForm(PasswordFields, UserForm):
    class Meta(UserForm.Meta):
        pass

    def clean(self):
        super().clean()
        self.check_passwords(User(email=self.cleaned_data.get("email", "")))
        return self.cleaned_data

    def save(self, commit=True):
        self.instance.set_password(self.cleaned_data["password1"])
        return super().save(commit)


@admin.register(User)
class UserAdmin(OperatorAdmin):
    can_add = can_change = True
    form = UserForm
    list_display = ["email", "display_name", "state", "has_mfa", "last_login"]
    list_filter = ["is_active"]
    search_fields = ["email", "display_name"]
    list_intro = "全員が、すべての操作を行えます。1人に1つずつ作り、共用しないでください。"
    readonly_fields = ["state", "has_mfa", "last_login"]
    operation_order = ["restart", "set_password", "reset_mfa", "stop"]

    def get_form(self, request, obj=None, change=False, **kwargs):
        return super().get_form(request, obj, change, **({} if obj else {"form": AddUserForm}), **kwargs)

    def get_fields(self, request, obj=None):
        return ["email", "display_name", *(self.readonly_fields if obj else ["password1", "password2"])]

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj else []

    def get_queryset(self, request):
        totp = Authenticator.objects.filter(user=OuterRef("pk"), type=Authenticator.Type.TOTP)
        return super().get_queryset(request).annotate(mfa=Exists(totp))

    @admin.display(description="二要素認証", ordering="mfa")
    def has_mfa(self, user):
        return "登録済み" if user.mfa else "未登録（次のログインで登録）"

    @admin.display(description="状態", ordering="is_active")
    def state(self, user):
        return "有効" if user.is_active else "停止中"

    def available(self, request, user):
        """自分には、停止・リセット・パスワードの設定を出さない（自分の分は二要素とパスワードの画面で変える）。"""
        return [] if user.pk == request.user.pk else super().available(request, user)

    def detail_context(self, request, user):
        if user.pk != request.user.pk:
            return {}
        return {
            "note": "これは今ログインしている自分のアカウントです。自分を停止することはできません。",
            "related": [("パスワードを変える", link("account_change_password")), ("二要素認証", link("mfa_index"))],
        }

    def _lock_other(self, request, user):
        """全員の行を同じ順でロックする。2人が同時に互いを止めて、誰も入れなくなるのを防ぐ。"""
        users = {u.pk: u for u in User.objects.select_for_update().order_by("pk")}
        if user.pk == request.user.pk:
            raise OperationError("自分のアカウントには使えません")
        if not users[request.user.pk].is_active:
            raise OperationError("このアカウントは停止されました")
        return users[user.pk], users.values()

    @operation("停止する", when=lambda u: u.is_active, danger=True, confirm=lambda u: [
        f"{u}さんは、すぐに管理画面を使えなくなります。後から解除できます。",
    ])
    def stop(self, request, user, data):
        user, users = self._lock_other(request, user)
        if not any(u.is_active and u.pk != user.pk for u in users):
            raise OperationError("最後の1人は停止できません")
        user.is_active = False
        user.save()
        record(request, "user_stopped", user)
        return "停止しました。"

    @operation("停止を解除する", when=lambda u: not u.is_active)
    def restart(self, request, user, data):
        user, _ = self._lock_other(request, user)
        user.is_active = True
        user.save()
        record(request, "user_restarted", user)
        return "停止を解除しました。"

    @operation("二要素認証をリセットする", danger=True, when=lambda u: u.authenticator_set.exists(), confirm=lambda u: [
        "認証アプリも復旧コードも使えなくなった時に使います。必ず本人に、電話などで確かめてください。",
        "今のログインは無効になり、次のログインで認証アプリの登録からやり直します。",
    ])
    def reset_mfa(self, request, user, data):
        user, _ = self._lock_other(request, user)
        Authenticator.objects.filter(user=user).delete()
        record(request, "user_mfa_reset", user)
        return "二要素認証をリセットしました。"

    @operation("パスワードを設定する", form=PasswordForm, confirm=lambda u: [
        "パスワードが分からなくなった時に使います。今のログインは無効になります。",
    ])
    def set_password(self, request, user, data):
        user, _ = self._lock_other(request, user)
        user.set_password(data["password1"])
        user.save()
        record(request, "user_password_set", user)
        return "パスワードを設定しました。"
