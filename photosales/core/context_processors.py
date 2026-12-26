from django.utils.functional import SimpleLazyObject

from .models import SiteSettings


def site(request):
    """全画面で `site`（事業者名、問い合わせ先、基本の色）を使えるようにする。"""
    return {"site": SimpleLazyObject(SiteSettings.load)}
