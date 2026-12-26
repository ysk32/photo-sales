import ipaddress

from django.conf import settings


def client_ip(request):
    """信頼できるプロキシの数だけ、X-Forwarded-Forを右から数える。"""
    ip = request.META.get("REMOTE_ADDR", "")
    if settings.TRUSTED_PROXY_COUNT:
        chain = [p.strip() for p in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if p.strip()]
        if len(chain) >= settings.TRUSTED_PROXY_COUNT:
            ip = chain[-settings.TRUSTED_PROXY_COUNT]
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None
