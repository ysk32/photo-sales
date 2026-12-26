from django.urls import path

from . import views_purchase as v

urlpatterns = [
    path("e/<uuid:event_id>/cart/", v.cart, name="cart"),
    path("e/<uuid:event_id>/cart/remove/<uuid:photo_id>/", v.cart_remove, name="cart_remove"),
    path("e/<uuid:event_id>/confirm/", v.confirm, name="confirm"),
    path("checkout/return/", v.checkout_return, name="checkout_return"),
    path("o/<str:token>", v.open_order_link, name="open_order_link"),
    path("orders/<str:number>/", v.order_detail, name="order_detail"),
    path("orders/<str:number>/receipt/", v.receipt, name="receipt"),
    path("orders/<str:number>/items/<int:item_id>/thumb", v.order_thumb, name="order_thumb"),
    path("orders/<str:number>/items/<int:item_id>/download", v.download, name="download"),
]
