from django.urls import path

from . import views

urlpatterns = [path("checkout/<str:session_id>/", views.checkout, name="dev_checkout")]
