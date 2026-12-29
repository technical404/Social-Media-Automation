"""OAuth unit tests: no network calls, real SQLite schema, real secret store.

Run: python -m unittest discover -s backend/tests -v
"""
import base64
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import unittest.mock
import re
import urllib.parse
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="socialai-oauth-test-")
os.environ["SOCIALAI_DATA_DIR"] = TMP
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend import oauth, secrets_store  # noqa: E402

MIGRATIONS = ROOT / "db" / "migrations"


def make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript((MIGRATIONS / "004_clients.sql").read_text(encoding="utf-8"))
    conn.executescript((MIGRATIONS / "010_social_oauth.sql").read_text(encoding="utf-8"))
    conn.executescript((MIGRATIONS / "014_wordpress_connection_kinds.sql").read_text(encoding="utf-8"))
    conn.execute("INSERT INTO clients(id, name) VALUES ('c1', 'Acme')")
    conn.execute("INSERT INTO clients(id, name) VALUES ('c2', 'Other')")
    conn.commit()
    return conn


def ensure_connection(conn, client_id: str, platform: str) -> str:
    import uuid

    connection_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO social_connections(id, client_id, platform) VALUES (?,?,?)",
        (connection_id, client_id, platform),
    )
    conn.commit()
    return connection_id


class OAuthPureTest(unittest.TestCase):
    def test_pkce_challenge_matches_verifier(self):
        verifier, challenge = oauth.make_pkce()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(challenge, expected)
        self.assertGreaterEqual(len(verifier), 43)

    def test_authorize_url_contains_state_scope_and_pkce(self):
        url = oauth.build_authorize_url(
            "x", "client-1", "http://127.0.0.1:8765/api/oauth/callback", "tweet.read", "state-1", "challenge-1"
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["client_id"], ["client-1"])
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:8765/api/oauth/callback"])
        self.assertEqual(query["state"], ["state-1"])
        self.assertEqual(query["scope"], ["tweet.read"])
        self.assertEqual(query["code_challenge"], ["challenge-1"])
        self.assertEqual(query["code_challenge_method"], ["S256"])

    def test_tiktok_uses_client_key(self):
        url = oauth.build_authorize_url("tiktok", "key-1", "https://example.com/cb", "user.info.basic", "s")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["client_key"], ["key-1"])
        self.assertNotIn("client_id", query)

    def test_redirect_uri_rules(self):
        oauth.validate_redirect_uri("http://127.0.0.1:8765/api/oauth/callback")
        oauth.validate_redirect_uri("http://localhost:8765/api/oauth/callback")
        oauth.validate_redirect_uri("https://example.com/oauth/callback")
        for bad in ("http://example.com/cb", "javascript:alert(1)", "ftp://127.0.0.1/cb"):
            with self.assertRaises(oauth.OAuthError):
                oauth.validate_redirect_uri(bad)

    def test_token_endpoint_auth_modes(self):
        redirect = "http://127.0.0.1:8765/api/oauth/callback"
        captured: dict = {}

        def fake_request(url, *, headers=None, form=None, method="GET", timeout=0):
            captured.update(
                {"url": url, "headers": headers or {}, "form": form or {}, "method": method}
            )
            return {"access_token": "tok", "expires_in": 3600}

        original = oauth._request_json
        oauth._request_json = fake_request
        try:
            # Secret in the body (LinkedIn, Google, Meta).
            oauth.exchange_code(
                "linkedin", {"app_client_id": "li", "client_secret": "secret"}, "code", redirect, None
            )
            self.assertEqual(captured["form"]["client_id"], "li")
            self.assertEqual(captured["form"]["client_secret"], "secret")
            self.assertEqual(captured["form"]["code"], "code")
            self.assertEqual(captured["form"]["redirect_uri"], redirect)
            self.assertNotIn("Authorization", captured["headers"])

            # HTTP Basic (Pinterest); the secret must not be in the body.
            oauth.exchange_code(
                "pinterest", {"app_client_id": "pin", "client_secret": "secret"}, "code", redirect, None
            )
            self.assertNotIn("client_id", captured["form"])
            self.assertNotIn("client_secret", captured["form"])
            decoded = base64.b64decode(captured["headers"]["Authorization"].split(" ", 1)[1]).decode()
            self.assertEqual(decoded, "pin:secret")

            # Public X client with PKCE and no secret.
            oauth.exchange_code("x", {"app_client_id": "x", "client_secret": ""}, "code", redirect, "verifier")
            self.assertEqual(captured["form"]["client_id"], "x")
            self.assertEqual(captured["form"]["code_verifier"], "verifier")
            self.assertNotIn("Authorization", captured["headers"])

            # TikTok uses client_key/client_secret in the body.
            oauth.exchange_code(
                "tiktok", {"app_client_id": "tt", "client_secret": "secret"}, "code", redirect, "verifier"
            )
            self.assertEqual(captured["form"]["client_key"], "tt")
            self.assertEqual(captured["form"]["client_secret"], "secret")
            self.assertEqual(captured["form"]["code_verifier"], "verifier")
        finally:
            oauth._request_json = original

    def test_refresh_keeps_scope_and_refresh_token_when_provider_omits_them(self):
        captured: dict = {}

        def fake_request(url, *, headers=None, form=None, method="GET", timeout=0):
            captured.update({"form": form or {}})
            return {"access_token": "new-token", "expires_in": 3600}

        original = oauth._request_json
        oauth._request_json = fake_request
        try:
            result = oauth.refresh_access_token(
                "linkedin",
                {"app_client_id": "li", "client_secret": "secret"},
                {"access_token": "old", "refresh_token": "ref", "scope": "openid profile"},
            )
        finally:
            oauth._request_json = original
        self.assertEqual(captured["form"]["grant_type"], "refresh_token")
        self.assertEqual(result["access_token"], "new-token")
        self.assertEqual(result["refresh_token"], "ref")
        self.assertEqual(result["scope"], "openid profile")


class OAuthDataTest(unittest.TestCase):
    def test_save_app_keeps_secret_out_of_sqlite(self):
        conn = make_conn()
        result = oauth.save_app(
            conn,
            {
                "platform": "facebook",
                "client_id": None,
                "app_client_id": "meta-app-id",
                "client_secret": "super-secret-value",
                "redirect_uri": "http://127.0.0.1:8765/api/oauth/callback",
                "scopes": "pages_show_list",
            },
        )
        row = conn.execute("SELECT * FROM social_oauth_apps WHERE id = ?", (result["id"],)).fetchone()
        self.assertEqual(row["app_client_id"], "meta-app-id")
        self.assertEqual(row["has_client_secret"], 1)
        self.assertNotIn("super-secret-value", repr(dict(row)))
        self.assertEqual(secrets_store.get_key(f"oauth-app:{result['id']}"), "super-secret-value")

    def test_client_app_overrides_workspace_app(self):
        conn = make_conn()
        oauth.save_app(
            conn,
            {"platform": "facebook", "client_id": None, "app_client_id": "global", "client_secret": "gsecret"},
        )
        oauth.save_app(
            conn,
            {"platform": "facebook", "client_id": "c1", "app_client_id": "client", "client_secret": "csecret"},
        )
        self.assertEqual(oauth.resolve_app(conn, "facebook", "c1")["app_client_id"], "client")
        self.assertEqual(oauth.resolve_app(conn, "facebook", "c2")["app_client_id"], "global")

    def test_delete_app_removes_override_and_secret(self):
        conn = make_conn()
        app = oauth.save_app(
            conn,
            {"platform": "facebook", "client_id": "c1", "app_client_id": "client-app", "client_secret": "secret"},
        )
        oauth.delete_app(conn, "facebook", "c1")
        self.assertIsNone(secrets_store.get_key(f"oauth-app:{app['id']}"))
        self.assertEqual(conn.execute("SELECT * FROM social_oauth_apps").fetchall(), [])
        oauth.delete_app(conn, "facebook", "c1")  # idempotent

        workspace = oauth.save_app(
            conn,
            {"platform": "linkedin", "client_id": None, "app_client_id": "ws-app", "client_secret": "secret"},
        )
        oauth.delete_app(conn, "linkedin", None)
        self.assertIsNone(secrets_store.get_key(f"oauth-app:{workspace['id']}"))
        self.assertEqual(conn.execute("SELECT * FROM social_oauth_apps").fetchall(), [])

    def test_begin_requires_secret_except_for_public_x(self):
        conn = make_conn()
        oauth.save_app(conn, {"platform": "linkedin", "client_id": None, "app_client_id": "li-id"})
        linkedin_connection = ensure_connection(conn, "c1", "linkedin")
        with self.assertRaises(oauth.OAuthError):
            oauth.begin(conn, linkedin_connection)
        oauth.save_app(conn, {"platform": "x", "client_id": None, "app_client_id": "x-id"})
        x_connection = ensure_connection(conn, "c1", "x")
        url = oauth.begin(conn, x_connection)
        self.assertIn("state=", url)

    def test_complete_marks_connected_and_stores_token(self):
        conn = make_conn()
        oauth.save_app(
            conn,
            {
                "platform": "linkedin",
                "client_id": None,
                "app_client_id": "li-id",
                "client_secret": "li-secret",
                "redirect_uri": "http://127.0.0.1:8765/api/oauth/callback",
            },
        )
        connection_id = ensure_connection(conn, "c1", "linkedin")
        url = oauth.begin(conn, connection_id)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

        original_exchange, original_profile = oauth.exchange_code, oauth.fetch_profile
        oauth.exchange_code = lambda *a, **k: {
            "access_token": "access-123",
            "refresh_token": "refresh-123",
            "token_type": "Bearer",
            "scope": "openid profile",
            "expires_at": None,
        }
        oauth.fetch_profile = lambda *a, **k: {"external_id": "42", "display_name": "Acme Page", "handle": "acme"}
        try:
            status, page = oauth.complete(conn, {"state": state, "code": "code-1"})
        finally:
            oauth.exchange_code, oauth.fetch_profile = original_exchange, original_profile

        self.assertEqual(status, 200)
        self.assertIn("connected", page.lower())
        row = conn.execute("SELECT * FROM social_connections WHERE id = ?", (connection_id,)).fetchone()
        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["handle"], "acme")
        self.assertEqual(row["external_id"], "42")
        stored = secrets_store.get_key(f"oauth-token:{connection_id}")
        self.assertIn("access-123", stored or "")
        self.assertIn("refresh-123", stored or "")

    def test_complete_rejects_unknown_state(self):
        conn = make_conn()
        status, _ = oauth.complete(conn, {"state": "not-a-real-state", "code": "x"})
        self.assertEqual(status, 400)

    def test_disconnect_and_cleanup_delete_tokens(self):
        conn = make_conn()
        oauth.save_app(
            conn,
            {"platform": "facebook", "client_id": "c1", "app_client_id": "app", "client_secret": "secret"},
        )
        connection_id = ensure_connection(conn, "c1", "facebook")
        oauth._save_token(connection_id, {"access_token": "tok", "refresh_token": "ref"})
        oauth.disconnect(conn, connection_id)
        row = conn.execute("SELECT * FROM social_connections WHERE id = ?", (connection_id,)).fetchone()
        self.assertEqual(row["status"], "not_connected")
        self.assertIsNone(secrets_store.get_key(f"oauth-token:{connection_id}"))

        app = conn.execute("SELECT id FROM social_oauth_apps WHERE client_id = 'c1'").fetchone()
        oauth._save_token(connection_id, {"access_token": "tok"})
        removed = oauth.cleanup_client(conn, "c1")
        self.assertEqual(removed, 1)
        self.assertIsNone(secrets_store.get_key(f"oauth-token:{connection_id}"))
        self.assertIsNone(secrets_store.get_key(f"oauth-app:{app['id']}"))

    def test_reconcile_marks_rows_without_stored_secrets(self):
        conn = make_conn()
        app = oauth.save_app(
            conn,
            {"platform": "facebook", "client_id": None, "app_client_id": "app", "client_secret": "secret"},
        )
        connection_id = ensure_connection(conn, "c1", "facebook")
        oauth._save_token(connection_id, {"access_token": "tok"})
        oauth._mark_connected(conn, connection_id, "facebook", {"access_token": "tok"}, {"display_name": "Acme"})

        # Simulate restoring a DB backup on another PC: the encrypted store is gone.
        secrets_store.set_key(f"oauth-app:{app['id']}", "")
        secrets_store.set_key(f"oauth-token:{connection_id}", "")

        self.assertEqual(oauth.reconcile_connections(conn), 1)
        row = conn.execute("SELECT * FROM social_connections WHERE id = ?", (connection_id,)).fetchone()
        self.assertEqual(row["status"], "not_connected")
        self.assertIn("Reconnect", row["last_error"])
        app_row = conn.execute("SELECT * FROM social_oauth_apps WHERE id = ?", (app["id"],)).fetchone()
        self.assertEqual(app_row["has_client_secret"], 0)

        # A connection whose token is still present stays connected.
        other = ensure_connection(conn, "c2", "facebook")
        oauth._save_token(other, {"access_token": "still-here"})
        oauth._mark_connected(conn, other, "facebook", {"access_token": "still-here"}, {})
        self.assertEqual(oauth.reconcile_connections(conn), 0)
        other_row = conn.execute("SELECT status FROM social_connections WHERE id = ?", (other,)).fetchone()
        self.assertEqual(other_row["status"], "connected")

    def test_reconcile_marks_undecryptable_tokens(self):
        conn = make_conn()
        connection_id = ensure_connection(conn, "c1", "facebook")
        oauth._save_token(connection_id, {"access_token": "tok"})
        oauth._mark_connected(conn, connection_id, "facebook", {"access_token": "tok"}, {})

        original = secrets_store.get_key

        def broken(key):
            if key == f"oauth-token:{connection_id}":
                raise OSError("simulated DPAPI failure")
            return original(key)

        secrets_store.get_key = broken
        try:
            self.assertEqual(oauth.reconcile_connections(conn), 1)
        finally:
            secrets_store.get_key = original

        row = conn.execute("SELECT * FROM social_connections WHERE id = ?", (connection_id,)).fetchone()
        self.assertEqual(row["status"], "not_connected")
        self.assertIn("decrypt", row["last_error"])


class FacebookPageConnectTest(unittest.TestCase):
    """Facebook publishing needs a Page: list Pages, then connect the chosen one."""

    USER_TOKEN = {
        "access_token": "user-token",
        "refresh_token": "",
        "token_type": "Bearer",
        "scope": "pages_show_list,pages_read_engagement,pages_manage_posts",
        "expires_at": "2030-01-01T00:00:00.000Z",
    }

    def setUp(self):
        self.conn = make_conn()
        oauth.save_app(
            self.conn,
            {
                "platform": "facebook",
                "client_id": None,
                "app_client_id": "meta-app",
                "client_secret": "meta-secret",
                "redirect_uri": "http://127.0.0.1:8765/api/oauth/callback",
            },
        )
        self.connection_id = ensure_connection(self.conn, "c1", "facebook")

    def tearDown(self):
        self.conn.close()

    def state(self) -> str:
        url = oauth.begin(self.conn, self.connection_id)
        return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

    def row(self) -> dict:
        return dict(
            self.conn.execute(
                "SELECT * FROM social_connections WHERE id = ?", (self.connection_id,)
            ).fetchone()
        )

    def stored(self) -> dict:
        return json.loads(secrets_store.get_key(f"oauth-token:{self.connection_id}") or "{}")

    @unittest.mock.patch("backend.oauth.exchange_code", return_value=USER_TOKEN)
    @unittest.mock.patch(
        "backend.oauth._facebook_pages",
        return_value=[
            {"page_id": "101", "name": "Acme Page", "username": "acmepage", "access_token": "page-token-1"}
        ],
    )
    def test_single_page_is_selected_automatically(self, _pages, _exchange):
        code, page = oauth.complete(self.conn, {"state": self.state(), "code": "abc"})
        self.assertEqual(code, 200)
        self.assertIn("Acme Page", page)
        row = self.row()
        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["external_id"], "101")
        self.assertEqual(row["display_name"], "Acme Page")
        self.assertEqual(row["handle"], "acmepage")
        # Page token is stored encrypted; SQLite only gets non-secret Page metadata.
        self.assertNotIn("page-token-1", repr(row))
        stored = self.stored()
        self.assertEqual(stored["access_token"], "page-token-1")
        self.assertEqual(stored["user_access_token"], "user-token")
        self.assertEqual(stored["page_id"], "101")

    @unittest.mock.patch("backend.oauth.exchange_code", return_value=USER_TOKEN)
    @unittest.mock.patch(
        "backend.oauth._facebook_pages",
        return_value=[
            {"page_id": "1", "name": "One", "username": "one", "access_token": "token-one"},
            {"page_id": "2", "name": "Two", "username": "", "access_token": "token-two"},
        ],
    )
    def test_several_pages_use_a_one_time_selection_token(self, _pages, _exchange):
        code, page = oauth.complete(self.conn, {"state": self.state(), "code": "abc"})
        self.assertEqual(code, 200)
        self.assertIn("Choose a Facebook Page", page)
        # Page access tokens must never appear in the HTML picker.
        self.assertNotIn("token-one", page)
        self.assertNotIn("token-two", page)
        self.assertEqual(self.row()["status"], "error")
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        self.assertIsNotNone(re.search(r'name="page_id" value="2"', page))

        code, selected = oauth.select_facebook_page(self.conn, token, "2")
        self.assertEqual(code, 200)
        self.assertIn("Two", selected)
        row = self.row()
        self.assertEqual(row["status"], "connected")
        self.assertEqual(row["external_id"], "2")
        self.assertEqual(row["display_name"], "Two")
        self.assertEqual(self.stored()["access_token"], "token-two")

        again, _ = oauth.select_facebook_page(self.conn, token, "2")
        self.assertEqual(again, 400)

    @unittest.mock.patch("backend.oauth.exchange_code", return_value=USER_TOKEN)
    @unittest.mock.patch("backend.oauth._facebook_pages", return_value=[])
    def test_zero_pages_is_a_clear_error(self, _pages, _exchange):
        code, page = oauth.complete(self.conn, {"state": self.state(), "code": "abc"})
        self.assertEqual(code, 400)
        self.assertIn("No Facebook Page", page)
        self.assertEqual(self.row()["status"], "error")

    def test_selection_token_expires(self):
        token = oauth._remember_facebook_pages(
            self.connection_id,
            [{"page_id": "1", "name": "One", "username": "one", "access_token": "t"}],
            self.USER_TOKEN,
        )
        with oauth._page_selection_lock:
            oauth._PAGE_SELECTIONS[token]["created_at"] -= oauth.STATE_TTL_SECONDS + 1
        code, page = oauth.select_facebook_page(self.conn, token, "1")
        self.assertEqual(code, 400)
        self.assertIn("expired", page.lower())

    def test_selection_rejects_a_page_outside_the_authorization(self):
        token = oauth._remember_facebook_pages(
            self.connection_id,
            [{"page_id": "1", "name": "One", "username": "one", "access_token": "t"}],
            self.USER_TOKEN,
        )
        code, _ = oauth.select_facebook_page(self.conn, token, "999")
        self.assertEqual(code, 400)
        self.assertEqual(self.row()["status"], "not_connected")

    @unittest.mock.patch(
        "backend.oauth._extend_facebook_token",
        return_value={**USER_TOKEN, "access_token": "user-new"},
    )
    @unittest.mock.patch(
        "backend.oauth._facebook_pages",
        return_value=[
            {"page_id": "101", "name": "Acme Page", "username": "acmepage", "access_token": "page-token-new"}
        ],
    )
    def test_refresh_renews_user_token_and_page_token(self, _pages, _extend):
        oauth._save_token(
            self.connection_id,
            {
                "access_token": "page-token-old",
                "user_access_token": "user-old",
                "page_id": "101",
                "expires_at": None,
            },
        )
        result = oauth.refresh(self.conn, self.connection_id)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["expires_at"])
        stored = self.stored()
        self.assertEqual(stored["access_token"], "page-token-new")
        self.assertEqual(stored["user_access_token"], "user-new")
        self.assertEqual(stored["page_id"], "101")
        self.assertEqual(_extend.call_args[0][3]["access_token"], "user-old")

    @unittest.mock.patch(
        "backend.oauth._extend_facebook_token",
        return_value={**USER_TOKEN, "access_token": "user-new"},
    )
    @unittest.mock.patch("backend.oauth._facebook_pages", return_value=[])
    def test_refresh_fails_when_the_page_is_gone(self, _pages, _extend):
        oauth._save_token(
            self.connection_id,
            {"access_token": "page-token", "user_access_token": "user-old", "page_id": "101"},
        )
        with self.assertRaises(oauth.OAuthError):
            oauth.refresh(self.conn, self.connection_id)
        self.assertEqual(self.row()["status"], "error")


if __name__ == "__main__":
    unittest.main()
