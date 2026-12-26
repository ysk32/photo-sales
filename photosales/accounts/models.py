from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.db import models
from django.db.models.functions import Lower
from django.utils.crypto import salted_hmac

from photosales.core.models import TimestampedModel


class UserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra):
        user = self.model(email=email.strip().lower(), **extra)
        user.set_password(password)
        user.save()
        return user

    def create_superuser(self, email, password=None, **extra):
        return self.create_user(email, password, is_staff=True, is_superuser=True, **extra)

    def get_by_natural_key(self, email):
        return self.get(email__iexact=email)


class User(TimestampedModel, AbstractBaseUser, PermissionsMixin):
    """段階1は全員が運営者。"""

    email = models.EmailField("メールアドレス", max_length=254, unique=True)
    display_name = models.CharField("表示名", max_length=100, blank=True)
    is_active = models.BooleanField("有効", default=True)
    is_staff = models.BooleanField("管理画面を使える", default=True)

    USERNAME_FIELD = EMAIL_FIELD = "email"
    objects = UserManager()

    class Meta:
        db_table = "users"
        verbose_name = verbose_name_plural = "運営者アカウント"
        constraints = [models.UniqueConstraint(Lower("email"), name="users_email_lower")]

    def __str__(self):
        return self.display_name or self.email

    def _get_session_auth_hash(self, secret=None):
        """ログインの印に、認証アプリの登録も含める。登録・付け替え・リセットで、ほかのログインが切れる。"""
        from allauth.mfa.models import Authenticator

        base = super()._get_session_auth_hash(secret)
        totp = Authenticator.objects.filter(user_id=self.pk, type=Authenticator.Type.TOTP).values_list("pk").first()
        if totp is None:
            return base
        return salted_hmac("photosales.accounts.totp", f"{base}{totp[0]}", secret=secret, algorithm="sha256").hexdigest()

    def save(self, *args, **kwargs):
        self.email = self.email.lower()
        super().save(*args, **kwargs)
