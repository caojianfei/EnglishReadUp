"""在临时数据库中验证登录、锁定和业务响应的访问控制。"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import time
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr

BACKEND = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8010"
HTTPS_ORIGIN = "https://reading.example.test"
USERNAME = "smoke-user"
PASSWORD = "smoke-password"
ANSWER = "X" * 5

sys.path.insert(0, str(BACKEND))


def fixture_env(data: Path, dist: Path) -> dict[str, str]:
    return {
        "DATA_DIR": str(data),
        "DB_PATH": str(data / "english.db"),
        "ECDICT_DB": str(data / "stardict.db"),
        "IPA_DICT_DIR": str(data),
        "DICT_AUTODOWNLOAD": "false",
        "AUDIO_ENABLED": "false",
        "LLM_API_KEY": "",
        "FRONTEND_DIST": str(dist),
        "SERVE_FRONTEND": "true",
        "AUTH_USERNAME": USERNAME,
        "AUTH_PASSWORD": PASSWORD,
        "AUTH_ORIGIN": f"{ORIGIN},{HTTPS_ORIGIN}",
    }


def seed_fixture() -> None:
    from app.config import settings
    from app.db import init_db, now_iso, tx
    from PIL import Image

    init_db()
    now = now_iso()
    asset = settings.assets_dir / "1"
    asset.mkdir()
    Image.new("RGB", (20, 20), "#5a6986").save(asset / "fixture.png")
    with wave.open(str(settings.audio_dir / "fixture.wav"), "wb") as audio:
        audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x80" * 800)
    with tx() as conn:
        conn.execute(
            """INSERT INTO articles (id, url, canonical_url, title, cover_path, status, created_at)
               VALUES (1, ?, ?, 'Authentication fixture', 'assets/1/fixture.png', 'done', ?)""",
            ("https://example.test/fixture", "https://example.test/fixture", now),
        )
        conn.execute(
            """INSERT INTO blocks (id, article_id, block_uid, order_index, type, text)
               VALUES (1, 1, 'fixture', 0, 'para', 'Learning data fixture.')"""
        )
        conn.execute(
            """INSERT INTO vocab (id, lemma, surface, meaning_cn, created_at)
               VALUES (1, 'fixture', 'fixture', '测试词条', ?)""",
            (now,),
        )
        conn.execute(
            """INSERT INTO audio_cache (word, accent, status, path, fetched_at)
               VALUES ('fixture', 'uk', 'ok', 'fixture.wav', ?)""",
            (now,),
        )


class SmokeAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        dist = temp / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<title>EnglishReadUp fixture</title>", encoding="utf-8")
        (dist / "assets" / "index-fixture.js").write_text("/* fixture */", encoding="utf-8")
        cls.enterClassContext(patch.dict(os.environ, fixture_env(temp / "data", dist)))

        from app.main import app
        from app.services import auth

        seed_fixture()
        cls.app = app
        cls.auth = auth
        cls.enterClassContext(patch.object(auth, "CAPTCHA_ALPHABET", "X"))
        cls.client = cls.enterClassContext(TestClient(app, base_url=ORIGIN))

    def setUp(self) -> None:
        from app.db import tx

        self.client.cookies.clear()
        self.auth._challenges.clear()
        self.auth._sessions.clear()
        with tx() as conn:
            conn.execute("DELETE FROM auth_lock")

    def body(self, client: TestClient | None = None, **overrides: str) -> dict[str, str]:
        client = self.client if client is None else client
        response = client.post("/api/auth/captcha", headers={"Origin": str(client.base_url)})
        self.assertEqual(response.status_code, 200, response.text[:100])
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        challenge = response.json()
        mime, encoded = challenge["image"].split(",", 1)
        self.assertEqual(mime, "data:image/png;base64")
        self.assertTrue(base64.b64decode(encoded).startswith(b"\x89PNG\r\n\x1a\n"))
        return {
            "username": USERNAME, "password": PASSWORD, "captcha": ANSWER.lower(),
            "captcha_id": challenge["id"], **overrides,
        }

    def login(self, body: dict[str, str], client: TestClient | None = None):
        client = self.client if client is None else client
        return client.post("/api/auth/login", headers={"Origin": str(client.base_url)}, json=body)

    def test_anonymous_access(self) -> None:
        redirect = self.client.get("/a/1?block=1&end=8", follow_redirects=False)
        self.assertEqual(redirect.status_code, 307)
        target = urlsplit(redirect.headers["Location"])
        self.assertEqual(target.path, "/login")
        self.assertEqual(parse_qs(target.query)["next"], ["/a/1?block=1&end=8"])
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/assets/index-fixture.js").status_code, 200)
        for path in (
            "/api/articles", "/api/health", "/api/auth/session", "/api/review/queue",
            "/media/1/fixture.png", "/api/dict/fixture/audio", "/api/articles/1/markdown",
            "/docs", "/redoc", "/openapi.json",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["X-Auth-Required"], "1")
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.post("/api/ai/stream").status_code, 401)
        self.assertEqual(self.client.post("/api/auth/captcha", headers={"Origin": "https://foreign.test"}).status_code, 403)
        invalid = self.login({"password": ["private-value"]})
        self.assertEqual(invalid.status_code, 400)
        self.assertNotIn("private-value", invalid.text)

    def test_authorized_routes_and_logout(self) -> None:
        body = self.body()
        login = self.login(body)
        self.assertEqual(login.status_code, 200, login.text)
        self.assertIn("HttpOnly", login.headers["Set-Cookie"])
        self.assertIn("SameSite=strict", login.headers["Set-Cookie"])
        self.assertNotIn("Secure", login.headers["Set-Cookie"])
        self.assertEqual(self.login(body).status_code, 400)
        session = self.client.get("/api/auth/session")
        self.assertEqual(session.json(), login.json())

        for path in ("/a/1", "/docs", "/api/health", "/api/vocab", "/api/review/queue"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)
        article = self.client.get("/api/articles/1")
        self.assertIn("Learning data fixture.", article.text)
        self.assertIn("测试词条", self.client.get("/api/vocab").text)
        media = self.client.get("/media/1/fixture.png")
        self.assertEqual(media.status_code, 200)
        self.assertEqual(media.headers["Content-Security-Policy"], "sandbox")
        self.assertEqual(media.headers["Cache-Control"], "private, no-store")
        export = self.client.get("/api/articles/1/markdown")
        self.assertEqual(export.status_code, 200)
        self.assertIn("attachment", export.headers["Content-Disposition"])

        audio_path = "/api/dict/fixture/audio"
        audio = self.client.get(audio_path, headers={"Referer": f"{ORIGIN}/a/1", "Range": "bytes=0-15"})
        self.assertEqual(audio.status_code, 206)
        self.assertTrue(audio.content.startswith(b"RIFF"))
        self.assertEqual(audio.headers["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.get(audio_path, headers={"Sec-Fetch-Site": "same-site"}).status_code, 403)
        self.assertEqual(self.client.get("/api/ai/health", headers={"Sec-Fetch-Site": "same-site"}).status_code, 403)

        from app.services import ai

        def run(_kind, *, on_delta, **_kwargs):
            on_delta("fixture delta")
            return {"result": "fixture"}

        stream_body = {"kind": "explain", "article_id": 1, "text": "Learning data fixture."}
        with patch.object(ai, "run", run):
            stream = self.client.post("/api/ai/stream", json=stream_body, headers={"Origin": ORIGIN})
        self.assertEqual(stream.status_code, 200)
        self.assertIn("event: delta", stream.text)
        self.assertIn("event: done", stream.text)
        self.assertEqual(stream.headers["Cache-Control"], "private, no-store, no-transform")

        token = self.client.cookies.get("er_session")
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 403)
        self.assertEqual(self.client.get("/api/auth/session").status_code, 200)
        self.assertEqual(self.client.post("/api/auth/logout", headers={"Origin": ORIGIN}).status_code, 204)
        self.assertEqual(self.client.get("/api/articles", headers={"Cookie": f"er_session={token}"}).status_code, 401)

    def test_account_lock_is_atomic_and_persistent(self) -> None:
        from app.db import init_db, tx

        self.assertEqual(self.login(self.body(password="wrong")).status_code, 401)
        self.assertEqual(self.login(self.body()).status_code, 200)
        bodies = [self.body(username="wrong"), self.body(captcha="wrong"), self.body(password="wrong")]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.login, bodies))
        self.assertEqual(sorted(result.status_code for result in results), [401, 401, 429])
        self.assertEqual(next(result for result in results if result.status_code == 429).headers["Retry-After"], "900")
        self.assertEqual(self.client.get("/api/auth/session").status_code, 200)
        with tx() as conn:
            deadline = conn.execute("SELECT locked_until FROM auth_lock").fetchone()[0]

        # Reinitializing against the same SQLite file preserves the lock.
        init_db()
        with TestClient(self.app, base_url=ORIGIN, client=("198.51.100.1", 50000)) as other:
            self.assertEqual(self.login(self.body(other), other).status_code, 429)
        with tx() as conn:
            self.assertEqual(conn.execute("SELECT locked_until FROM auth_lock").fetchone()[0], deadline)
            conn.execute("UPDATE auth_lock SET locked_until = ?", (int(time.time()) - 1,))
        self.assertEqual(self.login(self.body()).status_code, 200)
        with tx() as conn:
            self.assertIsNone(conn.execute("SELECT locked_until FROM auth_lock").fetchone())

    def test_expiration_https_and_required_credentials(self) -> None:
        from app.config import settings

        with patch.object(settings, "auth_password", SecretStr("")):
            with self.assertRaisesRegex(RuntimeError, "AUTH_PASSWORD"):
                self.auth.validate_config()

        origin = HTTPS_ORIGIN
        with TestClient(self.app, base_url=origin) as client:
            challenge = self.body(client)
            with patch.object(self.auth, "CAPTCHA_SECONDS", 0):
                expired_challenge = self.body(client)
            self.assertEqual(self.login(expired_challenge, client).status_code, 400)
            with patch.object(self.auth, "SESSION_SECONDS", 0):
                expired = self.login(challenge, client)
            self.assertEqual(expired.status_code, 200)
            self.assertEqual(client.get("/api/auth/session").status_code, 401)

            response = self.login(self.body(client), client)
            self.assertEqual(response.status_code, 200)
            cookie = response.headers["Set-Cookie"]
            self.assertIn("__Host-er_session=", cookie)
            self.assertIn("Secure", cookie)
            self.assertIn("Path=/", cookie)
            self.assertNotIn("Domain=", cookie)
            self.assertEqual(client.get("/api/auth/session").status_code, 200)

    def test_multi_origin_cookie_follows_request_origin(self) -> None:
        from app.config import settings

        self.assertEqual(settings.auth_origin, [ORIGIN, HTTPS_ORIGIN])
        # https 入口：__Host- 前缀 + Secure，完整登录/读会话/登出闭环。
        with TestClient(self.app, base_url=HTTPS_ORIGIN) as client:
            response = self.login(self.body(client), client)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("__Host-er_session=", response.headers["Set-Cookie"])
            self.assertEqual(client.get("/api/auth/session").status_code, 200)
            self.assertEqual(
                client.post("/api/auth/logout", headers={"Origin": HTTPS_ORIGIN}).status_code, 204
            )
            self.assertEqual(client.get("/api/auth/session").status_code, 401)
        # http 入口不受影响：仍是普通 er_session，无 Secure。
        response = self.login(self.body())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("er_session=", response.headers["Set-Cookie"])
        self.assertNotIn("Secure", response.headers["Set-Cookie"])
        self.assertEqual(self.client.get("/api/auth/session").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
