"""Scoped HTTP throttling for the synchronous market-backfill CLI.

AkShare functions may issue several HTTP calls. Limiting only the public SDK
function is therefore insufficient. This module counts requests at the
transport boundary, including requests redirects and curl retry attempts.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import inspect
import math
import threading
from urllib.parse import urljoin, urlsplit

from .base_fetcher import RateLimiter

_SCOPE_LOCK = threading.Lock()
_REDIRECTS = {301, 302, 303, 307, 308}


@contextmanager
def limited_http(
    rpm: float = 50,
    *,
    direct: bool = False,
    timeout: float | tuple[float, float] | None = (10, 30),
):
    """Share one token bucket across actual requests and synchronous curl IO.

    Patches are process-local and restored on exit, including exceptional
    exits. Enter once around the CLI's worker pool and exit after workers join;
    concurrent/nested scopes are rejected. The yielded object is the shared
    ``RateLimiter``. Do not also acquire from it at the SDK-method boundary.

    ``direct=True`` bypasses proxy settings only in this scope. The default
    preserves the environment. A non-None timeout overrides SDK timeouts.
    Opaque urllib3 retries are disabled; SDK-level retries remain available
    and each attempt acquires a token. Curl's GET/HEAD redirects are followed
    individually on the same host; other curl redirects raise explicitly.
    Synchronous AkShare clients are supported; async curl is outside scope.
    """
    if not math.isfinite(float(rpm)) or float(rpm) <= 0:
        raise ValueError("rpm must be finite and greater than zero")
    if timeout is not None:
        values = timeout if isinstance(timeout, tuple) else (timeout,)
        if len(values) not in (1, 2) or any(not math.isfinite(float(v)) or float(v) <= 0 for v in values):
            raise ValueError("timeout must contain one or two positive finite durations")
    if not _SCOPE_LOCK.acquire(blocking=False):
        raise RuntimeError("limited_http is already active in this process")

    changes = []
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        limiter = RateLimiter(rpm=rpm, capacity=1)
        original_send = HTTPAdapter.send
        send_signature = inspect.signature(original_send)

        @wraps(original_send)
        def metered_send(adapter, request, *args, **kwargs):
            bound = send_signature.bind(adapter, request, *args, **kwargs)
            options = dict(bound.arguments)
            options.pop("self", None)
            options.pop("request", None)
            if direct:
                options["proxies"] = {}
            if timeout is not None:
                options["timeout"] = timeout
            # Reuse the thread-safe pools without mutating a shared adapter.
            # A retry hidden inside urllib3 would otherwise evade this meter.
            one_attempt = object.__new__(type(adapter))
            one_attempt.__dict__ = adapter.__dict__.copy()
            one_attempt.max_retries = Retry(total=0, redirect=0)
            limiter.acquire()
            return original_send(one_attempt, request, **options)

        changes.append((HTTPAdapter, "send", original_send))
        HTTPAdapter.send = metered_send

        try:
            from curl_cffi.requests import Session as CurlSession
        except ImportError:
            CurlSession = None
        if CurlSession is not None:
            # Current curl retries call _request_once for every attempt.
            # Older versions have no retry loop and expose only request.
            method_name = "_request_once" if hasattr(CurlSession, "_request_once") else "request"
            original_curl = getattr(CurlSession, method_name)
            curl_signature = inspect.signature(original_curl)

            @wraps(original_curl)
            def metered_curl(session, method, url, *args, **kwargs):
                bound = curl_signature.bind(session, method, url, *args, **kwargs)
                options = dict(bound.arguments)
                options.pop("self", None)
                method = options.pop("method")
                url = options.pop("url")
                follow = options.get("allow_redirects")
                if follow is None:
                    follow = getattr(session, "allow_redirects", True)
                max_redirects = options.get("max_redirects")
                if max_redirects is None:
                    max_redirects = getattr(session, "max_redirects", 30)
                max_redirects = 30 if max_redirects < 0 else min(max_redirects, 30)
                options["allow_redirects"] = False
                options["max_redirects"] = 0
                if direct:
                    # Empty explicit proxy values also disable libcurl's own
                    # environment lookup, without changing os.environ/session.
                    options["proxy"] = None
                    options["proxies"] = {"http": "", "https": "", "all": ""}
                if timeout is not None:
                    options["timeout"] = timeout
                history = []
                while True:
                    limiter.acquire()
                    response = original_curl(session, method, url, **options)
                    location = response.headers.get("Location")
                    if not follow or response.status_code not in _REDIRECTS or not location:
                        response.history = history
                        return response
                    if len(history) >= max_redirects:
                        response.close()
                        raise requests.TooManyRedirects("curl redirect limit exceeded")
                    next_url = urljoin(str(response.url or url), location)
                    old_origin, new_origin = urlsplit(url), urlsplit(next_url)
                    # These public data endpoints use GET. Restrict the
                    # manual redirect implementation rather than implicitly
                    # forwarding a POST body or session credentials elsewhere.
                    if str(method).upper() not in {"GET", "HEAD"}:
                        response.close()
                        raise RuntimeError("limited_http does not follow curl redirects for request bodies")
                    if (
                        old_origin.hostname != new_origin.hostname
                        or new_origin.scheme not in {"http", "https"}
                        or (old_origin.scheme == "https" and new_origin.scheme != "https")
                        or new_origin.username is not None
                    ):
                        response.close()
                        raise RuntimeError("limited_http does not follow curl redirects to another origin")
                    response.close()
                    history.append(response)
                    url = next_url
                    # The Location already contains its query parameters.
                    options["params"] = None

            changes.append((CurlSession, method_name, original_curl))
            setattr(CurlSession, method_name, metered_curl)
        yield limiter
    finally:
        for owner, name, original in reversed(changes):
            setattr(owner, name, original)
        _SCOPE_LOCK.release()
