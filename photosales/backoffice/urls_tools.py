"""運営者の専用画面（A05・A08）。/admin/ の下に置く。どのビューにも operator_required を付ける。"""

from django.urls import path

from . import code_views, upload_views

urlpatterns = [
    path("upload/", upload_views.upload, name="backoffice_upload"),
    path("upload/publish/", upload_views.publish, name="backoffice_upload_publish"),
    path("upload/requeue/", upload_views.requeue, name="backoffice_upload_requeue"),
    path("upload/api/start/", upload_views.api_start, name="backoffice_upload_start"),
    path("upload/api/complete/", upload_views.api_complete, name="backoffice_upload_complete"),
    path("upload/api/status/", upload_views.api_status, name="backoffice_upload_status"),
    path("upload/photos/<uuid:photo_id>/<str:kind>", upload_views.photo_image, name="backoffice_photo_image"),
    path("codes/issue/", code_views.issue, name="code_issue"),
]
