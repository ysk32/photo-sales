from .models import AuditLog
from .net import client_ip


def record(action, target, *, request=None, actor="system", detail=None):
    """操作を記録する。detailにコード・トークン・署名URLを入れない。"""
    user = getattr(request, "user", None)
    return AuditLog.objects.create(
        actor_type=actor,
        actor_user=user if actor == "operator" and user and user.is_authenticated else None,
        action=action,
        target_type=target._meta.model_name,
        target_id=str(target.pk),
        ip=client_ip(request) if request else None,
        detail=detail or {},
    )
