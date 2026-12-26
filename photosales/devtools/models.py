from django.db import models


class DevSession(models.Model):
    """手元用の模擬の支払い画面。Stripeの代わりに状態だけを持つ。"""

    id = models.CharField(primary_key=True, max_length=60)
    data = models.JSONField()
    success_url = models.CharField(max_length=500)
    cancel_url = models.CharField(max_length=500)
    refunds = models.JSONField(default=list)
    disputes = models.JSONField(default=list)
