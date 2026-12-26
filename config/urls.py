from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from photosales.payment.webhooks import stripe_webhook

urlpatterns = [
    path("", include("photosales.storefront.urls_browse")),
    path("", include("photosales.storefront.urls_purchase")),
    path("webhooks/stripe", stripe_webhook, name="stripe_webhook"),
    # 専用の画面（A05・A08）はadminより先に置く
    path("admin/", include("photosales.backoffice.urls_tools")),
    path("admin/", admin.site.urls),
    path("accounts/", include("photosales.accounts.urls")),
]
if settings.DEBUG:
    urlpatterns.append(path("dev/", include("photosales.devtools.urls")))

handler404 = "photosales.storefront.views_browse.not_found"
