"""設定は環境変数で変える。何も指定しなければ手元の開発用になる。"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

BASE_DIR = Path(__file__).resolve().parent.parent
env = os.environ.get

DEBUG = env("PS_DEBUG", "1") == "1"


def secret(name, dev_value):
    """開発用の固定値は、DEBUGの時だけ使える。"""
    value = env(name)
    if value:
        return value
    if DEBUG:
        return dev_value
    raise ImproperlyConfigured(f"{name} を設定してください")


SECRET_KEY = secret("PS_SECRET_KEY", "dev-only-secret-key")
# アクセスコードのHMACの鍵。DBの外に置く（R6）
ACCESS_CODE_KEYS = {1: secret("PS_ACCESS_CODE_KEY", "dev-only-access-code-key").encode()}
ACCESS_CODE_KEY_VERSION = 1

ALLOWED_HOSTS = env("PS_ALLOWED_HOSTS", "*" if DEBUG else "").split(",")
CSRF_TRUSTED_ORIGINS = [o for o in env("PS_CSRF_TRUSTED_ORIGINS", "").split(",") if o]
# メールに書くURLの土台
SITE_URL = env("PS_SITE_URL", "http://127.0.0.1:8000").rstrip("/")
# 前段にある信頼できるプロキシの数。0ならX-Forwarded-Forを見ない
TRUSTED_PROXY_COUNT = int(env("PS_TRUSTED_PROXY_COUNT", "0"))

INSTALLED_APPS = [
    "photosales.backoffice.admin_config.BackofficeAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "procrastinate.contrib.django",
    "photosales.core",
    "photosales.accounts",
    "photosales.catalog",
    "photosales.access",
    "photosales.imaging",
    "photosales.ordering",
    "photosales.payment",
    "photosales.delivery",
    "photosales.storefront",
    "photosales.backoffice",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "photosales.core.context_processors.site",
            ]
        },
    }
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("PS_DB", "photosales"),
        "USER": env("PS_DB_USER", "photosales"),
        "PASSWORD": secret("PS_DB_PASSWORD", "photosales"),
        "HOST": env("PS_DB_HOST", "127.0.0.1"),
        "PORT": env("PS_DB_PORT", "5432"),
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = ["allauth.account.auth_backends.AuthenticationBackend"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{n}"}
    for n in ("UserAttributeSimilarityValidator", "MinimumLengthValidator", "CommonPasswordValidator")
]
AUTH_PASSWORD_VALIDATORS[1]["OPTIONS"] = {"min_length": 12}

LANGUAGE_CODE = "ja"
TIME_ZONE = "Asia/Tokyo"
USE_TZ = True
USE_I18N = True

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = env("PS_STATIC_ROOT", str(BASE_DIR / "staticfiles"))

# --- 保存先（S3互換のみ。すべて非公開） ---
S3_ENDPOINT_URL = env("PS_S3_ENDPOINT", "http://127.0.0.1:8333")
# ブラウザから見える住所。署名URLはこちらで作る
S3_PUBLIC_ENDPOINT_URL = env("PS_S3_PUBLIC_ENDPOINT", S3_ENDPOINT_URL)
S3_OPTIONS = {
    "bucket_name": env("PS_S3_BUCKET", "photosales"),
    "access_key": secret("PS_S3_ACCESS_KEY", "dev-access"),
    "secret_key": secret("PS_S3_SECRET_KEY", "dev-secret"),
    "endpoint_url": S3_ENDPOINT_URL,
    "region_name": env("PS_S3_REGION", "us-east-1"),
    "addressing_style": env("PS_S3_ADDRESSING_STYLE", "path"),
    # 省略するとSigV2の署名URLになりうるため必ず指定する（試作で確認）
    "signature_version": "s3v4",
    "file_overwrite": False,
}
STORAGES = {
    "default": {"BACKEND": "storages.backends.s3.S3Storage", "OPTIONS": S3_OPTIONS},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
SIGNED_URL_SECONDS = 300
UPLOAD_MAX_BYTES = 60 * 1024 * 1024
UPLOAD_MAX_PIXELS = 100_000_000

# --- 決済 ---
# 手元では模擬の決済（photosales.devtools）を使う。Stripeの実通信はテスト用APIキーが要る
STRIPE_API_KEY = env("PS_STRIPE_API_KEY", "")
STRIPE_API_BASE = env("PS_STRIPE_API_BASE", "")
STRIPE_WEBHOOK_SECRET = env("PS_STRIPE_WEBHOOK_SECRET", "whsec_dev" if DEBUG else "")
STRIPE_LIVEMODE = env("PS_STRIPE_LIVEMODE", "0") == "1"
PAYMENT_GATEWAY = (
    "photosales.devtools.gateway.DevGateway"
    if DEBUG and not STRIPE_API_KEY
    else "photosales.payment.gateway.StripeGateway"
)
if DEBUG:
    INSTALLED_APPS.append("photosales.devtools")

# --- メール（Django 6.1から MAILERS） ---
if env("PS_SMTP_HOST"):
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {
                "host": env("PS_SMTP_HOST"),
                "port": int(env("PS_SMTP_PORT", "587")),
                "username": env("PS_SMTP_USER", ""),
                "password": env("PS_SMTP_PASSWORD", ""),
                "use_tls": True,
            },
        }
    }
else:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.filebased.EmailBackend",
            "OPTIONS": {"file_path": env("PS_MAIL_DIR", str(BASE_DIR / "var/mail"))},
        }
    }
DEFAULT_FROM_EMAIL = env("PS_FROM_EMAIL", "noreply@example.com")

# --- 守り ---
# ログインの試行制限と使用済みの確認コードを、全プロセスで共有する（createcachetable が要る）
CACHES = {"default": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "django_cache"}}
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
if not DEBUG:
    SECURE_SSL_REDIRECT = env("PS_SSL_REDIRECT", "1") == "1"
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 30
    if TRUSTED_PROXY_COUNT:
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF],
    "style-src": [CSP.SELF],
    # 画像は /media/photos/… から署名URLへ転送するので、保存先も許す
    "img-src": [CSP.SELF, "data:", "blob:", S3_PUBLIC_ENDPOINT_URL],
    "connect-src": [CSP.SELF, S3_PUBLIC_ENDPOINT_URL],
    "form-action": [CSP.SELF, S3_PUBLIC_ENDPOINT_URL, "https://checkout.stripe.com"],
    "frame-ancestors": [CSP.NONE],
    "base-uri": [CSP.NONE],
    "object-src": [CSP.NONE],
}

# --- allauth（運営者のログインだけに使う） ---
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "none"
ACCOUNT_ADAPTER = "photosales.accounts.adapter.OperatorAdapter"
ACCOUNT_SESSION_REMEMBER = False  # 運営者のログインは、ブラウザを閉じるまで
MFA_ADAPTER = "photosales.accounts.mfa_adapter.EncryptedMFAAdapter"
# 二要素認証の秘密の値を暗号化する鍵。DBの外に置く。変えると全員が登録し直しになる
MFA_ENCRYPTION_KEY = secret("PS_MFA_KEY", "dev-only-mfa-key")
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes"]
MFA_TOTP_ISSUER = "写真販売"
LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "/admin/"
