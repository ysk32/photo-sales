from django.http import HttpResponse, HttpResponseNotFound
from django.template.loader import render_to_string

from photosales.core.models import SiteSettings


def theme_css(request):
    """運営者が選んだ基本の色。CSPでstyle属性を使えないため、CSSとして配る。"""
    response = HttpResponse(f":root{{--brand:{SiteSettings.load().brand_color}}}", content_type="text/css")
    response["Cache-Control"] = "public, max-age=300"
    return response


def not_found(request, exception=None):
    return HttpResponseNotFound(render_to_string("404.html", request=request))


def _todo(request, **kwargs):
    raise NotImplementedError


code_entry = album_list = photo_list = photo_detail = deletion_request = toggle_photo = photo_media = _todo
public_page = _todo
