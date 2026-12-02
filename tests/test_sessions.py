import asyncio
import sqlite3
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

# Import the app without initializing a real storage client or reading secrets.
with patch.dict("os.environ", {"SUPABASE_URL": "https://example.test", "SUPABASE_SECRET_KEY": "test", "SUPABASE_BUCKET": "test"}):
    with patch("supabase.create_client"):
        from app.database import get_db, load_query
        from app.main import app, lifespan
        from app.routers.auth import hash_password
        from app import sessions


class Cursor:
    def __init__(self, connection):
        self.cursor = connection.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, query, params):
        values = tuple(value.isoformat(sep=" ") if isinstance(value, datetime) else value for value in params)
        self.cursor.execute(query.replace("%s", "?"), values)

    def fetchone(self):
        row = self.cursor.fetchone()
        if row is None:
            return None
        result = dict(row)
        if "session_expires_at" in result:
            result["session_expires_at"] = datetime.fromisoformat(result["session_expires_at"])
        return result


class Database:
    """Run the production SQL against an isolated in-memory database."""

    def __init__(self):
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.create_function("GREATEST", 2, max)
        self.connection.executescript("""
            CREATE TABLE user (
                user_id INTEGER PRIMARY KEY, user_username TEXT, user_password TEXT,
                user_name TEXT, user_bio TEXT, user_profile_url TEXT
            );
            CREATE TABLE session (
                session_id TEXT PRIMARY KEY, user_id INTEGER, session_expires_at TEXT
            );
        """)
        self.connection.execute(
            "INSERT INTO user VALUES (1, 'demo', ?, 'Demo', '', NULL)",
            (hash_password("password"),),
        )
        self.commit()

    def cursor(self, **kwargs):
        return Cursor(self.connection)

    def commit(self):
        self.connection.commit()

    def add_session(self, session_id, expires_at):
        self.connection.execute(
            "INSERT INTO session VALUES (?, 1, ?)",
            (session_id, expires_at.isoformat(sep=" ")),
        )
        self.commit()

    def expires_at(self, session_id):
        row = self.connection.execute(
            "SELECT session_expires_at FROM session WHERE session_id = ?", (session_id,),
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()

        def override_db():
            yield self.db

        self.override_db = override_db
        app.dependency_overrides[get_db] = override_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.addCleanup(self.db.connection.close)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.now = datetime.now()

    def assert_session_cookie(self, response):
        cookie = response.headers["set-cookie"]
        self.assertIn("Max-Age=2592000", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertIn("Path=/", cookie)

    def test_authenticated_api_extends_database_and_cookie(self):
        self.db.add_session("active", self.now + timedelta(hours=1))
        self.client.cookies.set("session_id", "active")
        response = self.client.get("/api/v1/users/me")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["username"], "demo")
        self.assertGreaterEqual(self.db.expires_at("active"), self.now + timedelta(days=30))
        self.assert_session_cookie(response)

    def test_template_and_redirect_extend_cookie(self):
        for path, status in (("/timeline", 200), ("/", 302)):
            with self.subTest(path=path):
                self.db.connection.execute("DELETE FROM session")
                self.db.add_session("active", self.now + timedelta(hours=1))
                self.client.cookies.set("session_id", "active")
                response = self.client.get(path, follow_redirects=False)
                self.assertEqual(response.status_code, status)
                self.assert_session_cookie(response)
                self.assertGreaterEqual(self.db.expires_at("active"), self.now + timedelta(days=30))

    def test_expired_session_is_not_renewed(self):
        expired_at = self.now - timedelta(seconds=1)
        self.db.add_session("expired", expired_at)
        self.client.cookies.set("session_id", "expired")
        response = self.client.get("/api/v1/users/me")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(self.db.expires_at("expired"), expired_at)

    def test_session_expiring_exactly_now_is_rejected(self):
        self.db.add_session("boundary", self.now)
        self.client.cookies.set("session_id", "boundary")
        with patch("app.routers.auth.datetime") as clock:
            clock.now.return_value = self.now
            response = self.client.get("/api/v1/users/me")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("set-cookie", response.headers)

    def test_missing_and_unknown_session_are_rejected(self):
        for session_id in (None, "unknown"):
            with self.subTest(session_id=session_id):
                self.client.cookies.clear()
                if session_id:
                    self.client.cookies.set("session_id", session_id)
                response = self.client.get("/api/v1/users/me")
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("set-cookie", response.headers)

    def test_login_uses_same_lifetime(self):
        response = self.client.post("/api/v1/auth/login", json={"username": "demo", "password": "password"})
        self.assertEqual(response.status_code, 200)
        self.assert_session_cookie(response)
        session_id = response.cookies["session_id"]
        self.assertGreaterEqual(self.db.expires_at(session_id), self.now + timedelta(days=30))

    def test_logout_deletes_session_and_cookie(self):
        self.db.add_session("active", self.now + timedelta(hours=1))
        self.client.cookies.set("session_id", "active")
        response = self.client.post("/api/v1/auth/logout")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.db.expires_at("active"))
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertNotIn("Max-Age=2592000", response.headers["set-cookie"])

    def test_cleanup_deletes_only_expired_sessions_including_boundary(self):
        self.db.add_session("expired", self.now - timedelta(seconds=1))
        self.db.add_session("boundary", self.now)
        self.db.add_session("active", self.now + timedelta(seconds=1))
        with patch("app.sessions.get_db", self.override_db), patch("app.sessions.datetime") as clock:
            clock.now.return_value = self.now
            sessions.delete_expired_sessions()
        self.assertIsNone(self.db.expires_at("expired"))
        self.assertIsNone(self.db.expires_at("boundary"))
        self.assertIsNotNone(self.db.expires_at("active"))

    def test_refresh_query_does_not_shorten_or_revive_sessions(self):
        future = self.now + timedelta(days=31)
        expired = self.now - timedelta(seconds=1)
        self.db.add_session("active", future)
        self.db.add_session("expired", expired)
        with self.db.cursor() as cursor:
            for session_id in ("active", "expired", "unknown"):
                cursor.execute(load_query("auth.sql", "refresh_session"), (self.now + timedelta(days=30), session_id, self.now))
        self.db.commit()
        self.assertEqual(self.db.expires_at("active"), future)
        self.assertEqual(self.db.expires_at("expired"), expired)
        self.assertIsNone(self.db.expires_at("unknown"))


class CleanupLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_starts_immediately_and_waits_six_hours(self):
        stop = asyncio.Event()

        async def stop_waiting(awaitable, timeout):
            self.assertEqual(timeout, 6 * 60 * 60)
            stop.set()
            await awaitable

        with patch("app.sessions.delete_expired_sessions") as cleanup:
            with patch("app.sessions.asyncio.wait_for", side_effect=stop_waiting):
                await sessions.run_session_cleanup(stop)
        cleanup.assert_called_once_with()

    async def test_cleanup_failure_is_logged_and_next_interval_retries(self):
        stop = asyncio.Event()
        intervals = 0

        async def next_interval(awaitable, timeout):
            nonlocal intervals
            intervals += 1
            if intervals == 1:
                awaitable.close()
                raise asyncio.TimeoutError
            stop.set()
            await awaitable

        with patch("app.sessions.delete_expired_sessions", side_effect=[RuntimeError("DB unavailable"), None]) as cleanup:
            with patch("app.sessions.asyncio.wait_for", side_effect=next_interval):
                with self.assertLogs("app.sessions", level="ERROR"):
                    await sessions.run_session_cleanup(stop)
        self.assertEqual(cleanup.call_count, 2)

    async def test_cleanup_closes_connection_on_failure(self):
        db = Mock()
        db.cursor.side_effect = RuntimeError("DB unavailable")
        closed = Mock()

        def database():
            try:
                yield db
            finally:
                closed()

        with patch("app.sessions.get_db", database):
            with self.assertRaises(RuntimeError):
                sessions.delete_expired_sessions()
        closed.assert_called_once_with()
        db.commit.assert_not_called()

    async def test_lifespan_starts_and_stops_cleanup(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def cleanup(stop):
            started.set()
            await stop.wait()
            stopped.set()

        with patch("app.main.run_session_cleanup", side_effect=cleanup):
            async with lifespan(app):
                await asyncio.wait_for(started.wait(), timeout=1)
                self.assertFalse(stopped.is_set())
        self.assertTrue(stopped.is_set())


if __name__ == "__main__":
    unittest.main()
