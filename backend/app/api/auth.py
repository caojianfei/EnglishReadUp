from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError

from ..config import settings
from ..services import auth

router = APIRouter(prefix="/api/auth", tags=["登录"])

_PLAIN_COOKIE = "er_session"
_HOST_COOKIE = "__Host-er_session"  # __Host- 前缀：浏览器强制 Secure + Path=/ + 无 Domain


def session_cookie_value(request: Request) -> str | None:
    """读取请求携带的会话 cookie。

    同一站点只会持有两个候选名之一（https 入口发 __Host- 前缀名，
    http 入口发普通名，且按域隔离），依次尝试即可。
    """
    return request.cookies.get(_HOST_COOKIE) or request.cookies.get(_PLAIN_COOKIE)


def cookie_name(request: Request) -> str:
    # AccessMiddleware 校验 Origin 时会把命中的入口写入 request.state.auth_origin，
    # cookie 属性跟随它（而不是全局配置），这样 http/https 多入口可以共存。
    origin = getattr(request.state, "auth_origin", None) or settings.auth_origin[0]
    return _HOST_COOKIE if origin.startswith("https://") else _PLAIN_COOKIE


def cookie_options(request: Request) -> dict:
    return {"secure": cookie_name(request) == _HOST_COOKIE, "httponly": True, "samesite": "strict"}


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)
    captcha_id: str = Field(min_length=1, max_length=64)
    captcha: str = Field(min_length=1, max_length=32)


@router.post("/captcha")
def captcha() -> dict[str, str]:
    return auth.new_captcha()


@router.post("/login")
async def login(request: Request) -> JSONResponse:
    # Validation errors for this route must never echo the submitted password.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16_384:
            raise HTTPException(413, "登录请求过大")
        body.extend(chunk)
    try:
        payload = LoginIn.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "请输入账号、密码和验证码") from None
    try:
        await run_in_threadpool(
            auth.attempt_login, payload.username, payload.password, payload.captcha_id, payload.captcha
        )
    except auth.LoginRejected as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        raise HTTPException(exc.status, exc.detail, headers=headers) from None

    token, expires_at = auth.new_session(session_cookie_value(request))
    response = JSONResponse({"expires_at": expires_at})
    response.set_cookie(cookie_name(request), token, max_age=auth.SESSION_SECONDS, **cookie_options(request))
    return response


@router.get("/session")
def session(request: Request) -> dict[str, int]:
    return {"expires_at": request.state.session_expires_at}


@router.post("/logout", status_code=204)
def logout(request: Request) -> Response:
    auth.revoke_session(session_cookie_value(request))
    response = Response(status_code=204)
    response.delete_cookie(cookie_name(request), **cookie_options(request))
    return response
