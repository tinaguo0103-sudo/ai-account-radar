"""网站接口共用的目标地址检查和请求策略。"""
from __future__ import annotations

import urllib.request
from urllib.parse import SplitResult, urlsplit


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_endpoint(url: str, error: type[RuntimeError], *, local_only: bool = False) -> SplitResult:
    try:
        target = urlsplit(url)
        if not target.hostname or target.username is not None or target.port == 0:
            raise ValueError
    except ValueError:
        raise error("website_endpoint_invalid") from None
    if local_only and (target.scheme != "http" or target.hostname not in LOOPBACK_HOSTS):
        raise error("source_control_endpoint_not_loopback")
    if target.scheme != "https" and not (target.scheme == "http" and target.hostname in LOOPBACK_HOSTS):
        raise error("website_https_required")
    return target


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 接口固定，不能把业务凭据、Sites 凭据或请求体转发给重定向目标。
        return None


def open_request(url: str, *, error: type[RuntimeError], timeout: float, **options):
    target = validate_endpoint(url, error)
    handlers = [_NoRedirect()]
    if target.hostname in LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, **options)
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)
