"""Limit repeated failed sign-ins per client address and username."""

import hashlib
import ipaddress

from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.core.cache import cache


def client_address(request):
    remote = request.META.get("REMOTE_ADDR", "")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    try:
        # Only the local reverse proxy may name the client; others could forge it.
        behind_local_proxy = ipaddress.ip_address(remote).is_loopback
    except ValueError:
        behind_local_proxy = False
    if behind_local_proxy and forwarded:
        return forwarded.rsplit(",", 1)[-1].strip()
    return remote


def _cache_key(request, username):
    identity = f"{client_address(request)}|{str(username).lower()}"
    return f"login-failures:{hashlib.sha256(identity.encode()).hexdigest()}"


def login_blocked(request, username):
    return cache.get(_cache_key(request, username), 0) >= settings.LOGIN_MAX_FAILURES


def record_login_failure(request, username):
    key = _cache_key(request, username)
    # The window starts at the first failure and is not extended by later ones.
    if not cache.add(key, 1, settings.LOGIN_FAILURE_WINDOW_SECONDS):
        try:
            cache.incr(key)
        except ValueError:
            cache.add(key, 1, settings.LOGIN_FAILURE_WINDOW_SECONDS)


def clear_login_failures(request, username):
    cache.delete(_cache_key(request, username))


class ThrottledModelBackend(ModelBackend):
    """Password sign-in for both the API and Django admin."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if request is None or username is None or password is None:
            return super().authenticate(request, username=username, password=password, **kwargs)
        if login_blocked(request, username):
            return None
        user = super().authenticate(request, username=username, password=password, **kwargs)
        if user is None:
            record_login_failure(request, username)
        else:
            clear_login_failures(request, username)
        return user
