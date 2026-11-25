"""单账号的验证码、会话与持久化锁定。"""

from __future__ import annotations

import base64
import math
import secrets
import time
from hashlib import sha256
from io import BytesIO
from threading import Lock

from PIL import Image, ImageDraw, ImageFont

from ..config import settings
from ..db import tx

CAPTCHA_SECONDS = 5 * 60
LOCK_SECONDS = 15 * 60
SESSION_SECONDS = 7 * 24 * 60 * 60
MAX_CHALLENGES = 512
CAPTCHA_ALPHABET = "23456789ACDEFGHJKLMNPQRTUVWXY"

_guard = Lock()
_challenges: dict[str, tuple[str, int]] = {}
_sessions: dict[bytes, int] = {}


def validate_config() -> None:
    if not settings.auth_username.strip() or not settings.auth_password.get_secret_value().strip():
        raise RuntimeError("请先在 backend/.env 填写 AUTH_USERNAME 和 AUTH_PASSWORD")
    if len(settings.auth_username) > 128 or len(settings.auth_password.get_secret_value()) > 1024:
        raise RuntimeError("AUTH_USERNAME 最多 128 个字符，AUTH_PASSWORD 最多 1024 个字符")


def _captcha_png(answer: str) -> bytes:
    random = secrets.SystemRandom()
    width, height = 164, 52
    image = Image.new("RGB", (width, height), "#f5f7fb")
    draw = ImageDraw.Draw(image)
    for _ in range(320):
        draw.point((random.randrange(width), random.randrange(height)), fill="#aebbd0")
    for i, char in enumerate(answer):
        tile = Image.new("RGBA", (32, 45))
        font = ImageFont.load_default(size=random.randint(27, 33))
        ImageDraw.Draw(tile).text((16, 23), char, anchor="mm", font=font, fill="#253957")
        tile = tile.rotate(random.randint(-23, 23), resample=Image.Resampling.BICUBIC)
        image.paste(tile, (i * 29 + 8, random.randint(0, 7)), tile)
    for _ in range(3):
        draw.line(
            (0, random.randrange(height), width, random.randrange(height)),
            fill="#7e90a9",
        )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def new_captcha() -> dict[str, str]:
    answer = "".join(secrets.choice(CAPTCHA_ALPHABET) for _ in range(5))
    image = base64.b64encode(_captcha_png(answer)).decode("ascii")
    challenge_id = secrets.token_urlsafe(24)
    with _guard:
        now = int(time.time())
        expired = [key for key, (_, end) in _challenges.items() if end <= now]
        for key in expired:
            del _challenges[key]
        if len(_challenges) >= MAX_CHALLENGES:
            del _challenges[next(iter(_challenges))]
        _challenges[challenge_id] = answer, now + CAPTCHA_SECONDS
    return {"id": challenge_id, "image": f"data:image/png;base64,{image}"}


class LoginRejected(Exception):
    def __init__(self, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


def attempt_login(username: str, password: str, challenge_id: str, captcha: str) -> None:
    """在同一写事务中读取、更新失败计数，确保跨请求不能越过第三次锁定。"""
    rejection = None
    with tx() as conn:
        now = time.time()
        row = conn.execute("SELECT failures, locked_until FROM auth_lock WHERE id = 1").fetchone()
        locked_until = row["locked_until"] if row else 0
        if locked_until > now:
            raise LoginRejected(429, "账号已锁定，请稍后再试", math.ceil(locked_until - now))

        with _guard:
            challenge = _challenges.pop(challenge_id, None)
        if challenge is None or challenge[1] <= now:
            raise LoginRejected(400, "验证码已失效，请换一张")

        matches = (
            _credentials_equal(username, settings.auth_username),
            _credentials_equal(password, settings.auth_password.get_secret_value()),
            secrets.compare_digest(captcha.strip().upper().encode(), challenge[0].encode()),
        )
        if all(matches):
            conn.execute("DELETE FROM auth_lock WHERE id = 1")
        else:
            failures = row["failures"] + 1 if row and not locked_until else 1
            new_deadline = math.ceil(now + LOCK_SECONDS) if failures >= 3 else 0
            conn.execute(
                """INSERT INTO auth_lock (id, failures, locked_until) VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     failures = excluded.failures, locked_until = excluded.locked_until""",
                (failures, new_deadline),
            )
            rejection = (
                LoginRejected(429, "账号已锁定，请稍后再试", LOCK_SECONDS)
                if new_deadline else LoginRejected(401, "账号、密码或验证码错误")
            )
    if rejection is not None:
        raise rejection


def _credentials_equal(value: str, expected: str) -> bool:
    return secrets.compare_digest(sha256(value.encode()).digest(), sha256(expected.encode()).digest())


def _session_key(token: str) -> bytes:
    return sha256(token.encode()).digest()


def new_session(previous_token: str | None) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + SESSION_SECONDS
    with _guard:
        expired = [key for key, end in _sessions.items() if end <= now]
        for key in expired:
            del _sessions[key]
        if previous_token:
            _sessions.pop(_session_key(previous_token), None)
        _sessions[_session_key(token)] = expires_at
    return token, expires_at


def session_expiry(token: str | None) -> int | None:
    if not token:
        return None
    key = _session_key(token)
    with _guard:
        expires_at = _sessions.get(key, 0)
        if expires_at > time.time():
            return expires_at
        _sessions.pop(key, None)
    return None


def revoke_session(token: str | None) -> None:
    if token:
        with _guard:
            _sessions.pop(_session_key(token), None)
