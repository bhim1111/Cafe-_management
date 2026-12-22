"""Client IP detection and cache-backed rate limiting.

Behind a reverse proxy (Render, Cloudflare, nginx) REMOTE_ADDR is the proxy's
address, so every visitor would share one rate-limit bucket. Configure where
the real client address comes from with settings:

* CLIENT_IP_HEADER: a header set by a proxy you trust that holds exactly one
  client IP, for example "True-Client-IP" (Cloudflare, in front of Render) or
  "CF-Connecting-IP". Clients must not be able to reach the app without
  passing through that proxy, or they could forge the header.
* TRUSTED_PROXY_COUNT: when using X-Forwarded-For instead, the number of
  proxies you control that append to it. The client IP is taken that many
  entries from the right, so values a client prepends are ignored.

If neither is configured, or the configured source is missing or not a valid
IP address, REMOTE_ADDR is used.
"""

import hashlib
import ipaddress

from django.conf import settings
from django.core.cache import cache


def _valid_ip(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def client_ip(request):
    header = getattr(settings, "CLIENT_IP_HEADER", "")
    if header:
        meta_key = "HTTP_" + header.upper().replace("-", "_")
        ip = _valid_ip(request.META.get(meta_key))
        if ip:
            return ip

    proxy_count = getattr(settings, "TRUSTED_PROXY_COUNT", 0)
    if proxy_count:
        forwarded = [part.strip() for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if part.strip()]
        if len(forwarded) >= proxy_count:
            ip = _valid_ip(forwarded[-proxy_count])
            if ip:
                return ip

    return _valid_ip(request.META.get("REMOTE_ADDR")) or "unknown"


def _key(scope, value):
    digest = hashlib.sha256(str(value).strip().lower().encode("utf-8")).hexdigest()
    return f"cafe-rate:{scope}:{digest}"


def hit(scope, value, limit, window=60 * 60):
    """Count one attempt and return True if the limit is now exceeded."""
    key = _key(scope, value)
    if cache.add(key, 1, timeout=window):
        return 1 > limit
    try:
        count = cache.incr(key)
    except ValueError:
        # The key expired between add() and incr(); start a new window.
        cache.add(key, 1, timeout=window)
        count = 1
    return count > limit


def is_blocked(scope, value, limit):
    """Return True if `limit` attempts have already been recorded, without counting one."""
    return (cache.get(_key(scope, value)) or 0) >= limit


def reset(scope, value):
    cache.delete(_key(scope, value))
