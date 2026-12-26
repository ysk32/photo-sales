from django.urls import path

from . import views_browse as v

urlpatterns = [
    path("theme.css", v.theme_css, name="theme_css"),
    path("", v.code_entry, name="code_entry"),
    path("e/<uuid:event_id>/", v.album_list, name="album_list"),
    path("albums/<uuid:album_id>/", v.photo_list, name="photo_list"),
    path("photos/<uuid:photo_id>/", v.photo_detail, name="photo_detail"),
    path("photos/<uuid:photo_id>/request/", v.deletion_request, name="deletion_request"),
    path("photos/<uuid:photo_id>/select/", v.toggle_photo, name="toggle_photo"),
    path("media/photos/<uuid:photo_id>/<str:size>", v.photo_media, name="photo_media"),
    path("about/", v.public_page, {"page": "about"}, name="about"),
    path("legal/tokushoho/", v.public_page, {"page": "tokushoho"}, name="tokushoho"),
    path("legal/privacy/", v.public_page, {"page": "privacy"}, name="privacy"),
    path("legal/terms/", v.public_page, {"page": "terms"}, name="terms"),
]
