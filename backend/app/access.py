"""HTTP access checks, including file responses and streaming routes."""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .api.auth import session_cookie_value
from .config import settings
from .services.auth import session_expiry

_PUBLIC_POSTS = {"/api/auth/captcha", "/api/auth/login", "/api/auth/logout"}
_DOCS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
_READ_METHODS = {"GET", "HEAD"}


def _in_namespace(path: str, namespace: str) -> bool:
    return path == namespace or path.startswith(namespace + "/")


def _page_request(path: str, method: str) -> bool:
    return (
        method in _READ_METHODS
        and not any(_in_namespace(path, prefix) for prefix in ("/api", "/media", "/assets"))
        and path.rstrip("/") not in _DOCS
        and "." not in path.rsplit("/", 1)[-1]
    )


def _login_redirect(scope: Scope) -> RedirectResponse:
    raw_path = scope.get("raw_path")
    target = raw_path.decode("ascii", errors="replace") if raw_path else scope["path"]
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        target = "/"
    elif scope["query_string"]:
        target += "?" + scope["query_string"].decode("ascii", errors="replace")
    return RedirectResponse("/login?" + urlencode({"next": target}))


def _same_origin_read(request: Request) -> bool:
    headers = request.headers
    site = headers.get("sec-fetch-site")
    if site and site != "same-origin":
        return False
    origin = headers.get("origin")
    if origin is not None:
        return origin in settings.auth_origin
    if site == "same-origin" or headers.get("x-englishreadup-request") == "1":
        return True
    # Native audio does not set custom headers. Plain HTTP may omit Fetch Metadata.
    referer = headers.get("referer", "")
    try:
        parts = urlsplit(referer)
    except ValueError:
        return False
    return f"{parts.scheme}://{parts.netloc}" in settings.auth_origin


class AccessMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        path, method = scope["path"], request.method
        public_asset = method in _READ_METHODS and path.startswith("/assets/")

        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if not public_asset:
                    cache_control = "private, no-store"
                    if "no-transform" in headers.get("cache-control", ""):
                        cache_control += ", no-transform"
                    headers["Cache-Control"] = cache_control
                headers["Referrer-Policy"] = "same-origin"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        public_page = method in _READ_METHODS and (path == "/login" or public_asset)
        public_post = method == "POST" and path in _PUBLIC_POSTS
        if not (public_page or public_post):
            expires_at = session_expiry(session_cookie_value(request))
            if expires_at is None:
                if _page_request(path, method):
                    response = _login_redirect(scope)
                else:
                    response = JSONResponse(
                        {"detail": "请先登录"}, status_code=401, headers={"X-Auth-Required": "1"}
                    )
                await response(scope, receive, send_private)
                return
            request.state.session_expires_at = expires_at

        # These GETs can enroll a word, download an audio file, or call the model.
        if method in _READ_METHODS:
            has_side_effect = _in_namespace(path, "/api/dict") or path.rstrip("/") == "/api/ai/health"
            allowed = not has_side_effect or _same_origin_read(request)
        else:
            origin = request.headers.get("origin")
            allowed = origin in settings.auth_origin
            if allowed:
                # 记录命中的入口，cookie 属性（__Host-/Secure 与否）跟随它。
                request.state.auth_origin = origin
        if not allowed:
            response = JSONResponse({"detail": "请求来源无效"}, status_code=403)
            await response(scope, receive, send_private)
            return

        await self.app(scope, receive, send_private)
