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
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    return str(getattr(address, "ipv4_mapped", None) or address)


def rate_limit_ip(request):
    """試行の制限で、同じ相手とみなす単位。

    IPv6は1つの回線に2の64乗個のIPが割り当てられるので、前半の64ビットでまとめる。
    """
    ip = client_ip(request)
    if ip and ":" in ip:
        return str(ipaddress.ip_network(f"{ip.partition('%')[0]}/64", strict=False).network_address)
    return ip
