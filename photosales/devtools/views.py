from django.shortcuts import get_object_or_404, redirect, render

from .gateway import DevGateway
from .models import DevSession


def checkout(request, session_id):
    row = get_object_or_404(DevSession, pk=session_id)
    if request.method == "POST" and row.data["status"] == "open":
        action = request.POST.get("action")
        if action == "pay":
            DevGateway.pay(row.pk)
        elif action == "expire":
            DevGateway().expire_session(row.pk)
        elif action == "back":
            return redirect(row.cancel_url)
        # action=="wait" は、支払いの確認が遅れている状態を試すためのもの
        return redirect(row.success_url)
    return render(request, "devtools/checkout.html", {"row": row})
