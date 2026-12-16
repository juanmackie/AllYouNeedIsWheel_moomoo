"""
S01 — loopback HTTP trust boundary.

Ensures the single-user loopback app rejects cross-origin state-changing requests
and invalid Host headers while preserving deliberate local clients (curl, Python,
same-origin browser fetches).
"""

import base64
import unittest
from unittest.mock import MagicMock, patch

from api import is_loopback_host, is_loopback_origin
from core.run_model import RefreshAttempt

_ACCEPTED_REFRESH = RefreshAttempt(attempt_id="accepted-attempt", run_id=None, state="queued")


class TestLoopbackHost(unittest.TestCase):
    """Unit coverage for the Host-header validator."""

    def test_accepts_loopback_hosts(self):
        for host in (
            "localhost",
            "localhost:8000",
            "127.0.0.1",
            "127.0.0.1:8000",
            "[::1]",
            "[::1]:8000",
            "127.0.0.2:9000",
        ):
            with self.subTest(host=host):
                self.assertTrue(is_loopback_host(host), host)

    def test_rejects_foreign_hosts(self):
        for host in (
            "untrusted.example",
            "example.com:8000",
            "evil.com",
            "127.0.0.1.evil.com",
            "10.0.0.5",
            "not-a-host",
            "127.0.0.1:8000@evil.com",
            "127.0.0.1:notaport.evil.com",
            "[::1]:notaport",
            "::1:8000",
        ):
            with self.subTest(host=host):
                self.assertFalse(is_loopback_host(host), host)


class TestLoopbackOrigin(unittest.TestCase):
    """Unit coverage for the Origin-header validator."""

    def test_accepts_loopback_origins(self):
        for origin in ("http://localhost:8000", "http://127.0.0.1:8000", "https://localhost", "http://[::1]:8000"):
            with self.subTest(origin=origin):
                self.assertTrue(is_loopback_origin(origin))

    def test_rejects_foreign_and_malformed_origins(self):
        for origin in (
            "https://untrusted.example",
            "http://evil.com:8000",
            "null",
            "file:///tmp/x",
            "ftp://127.0.0.1",
            "",
        ):
            with self.subTest(origin=origin):
                self.assertFalse(is_loopback_origin(origin), origin)


class TestLoopbackTrustBoundaryRoutes(unittest.TestCase):
    """Route-level enforcement for the state-changing refresh endpoint."""

    def setUp(self):
        from api import create_app

        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    @patch("api.routes.run._get_runner")
    @patch("api.routes.run.start_background_refresh", return_value=_ACCEPTED_REFRESH)
    def test_post_with_foreign_origin_rejected(self, mock_refresh, mock_get_runner):
        mock_get_runner.return_value = MagicMock()
        response = self.client.post(
            "/api/run/refresh",
            headers={"Origin": "https://untrusted.example"},
        )
        self.assertEqual(response.status_code, 403)
        data = response.get_json()
        self.assertEqual(data["error_code"], "loopback_trust_boundary")
        self.assertEqual(data["reason"], "disallowed_origin")
        mock_refresh.assert_not_called()

    @patch("api.routes.run._get_runner")
    @patch("api.routes.run.start_background_refresh", return_value=_ACCEPTED_REFRESH)
    def test_post_with_invalid_host_rejected(self, mock_refresh, mock_get_runner):
        mock_get_runner.return_value = MagicMock()
        response = self.client.post(
            "/api/run/refresh",
            headers={"Host": "untrusted.example"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["reason"], "invalid_host")
        mock_refresh.assert_not_called()

    @patch("api.routes.run._get_runner")
    @patch("api.routes.run.start_background_refresh", return_value=_ACCEPTED_REFRESH)
    def test_post_loopback_origin_allowed(self, mock_refresh, mock_get_runner):
        mock_get_runner.return_value = MagicMock()
        response = self.client.post(
            "/api/run/refresh",
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        self.assertEqual(response.status_code, 202)
        mock_refresh.assert_called_once()

    @patch("api.routes.run._get_runner")
    @patch("api.routes.run.start_background_refresh", return_value=_ACCEPTED_REFRESH)
    def test_post_nonbrowser_client_without_origin_allowed(self, mock_refresh, mock_get_runner):
        # curl / Python requests send no Origin header; they are preserved.
        mock_get_runner.return_value = MagicMock()
        response = self.client.post("/api/run/refresh")
        self.assertEqual(response.status_code, 202)
        mock_refresh.assert_called_once()

    def test_get_read_only_route_unaffected(self):
        # GET (no Origin, loopback host) passes through the guard.
        response = self.client.get("/api/run")
        self.assertEqual(response.status_code, 200)


class TestRemoteTrustedHostAndAuthBoundary(unittest.TestCase):
    """Remote host access fails closed unless WHEEL_AUTH_TOKEN is configured."""

    def test_trusted_hosts_without_auth_token_refuses_app_creation(self):
        from api import create_app

        with self.assertRaises(ValueError):
            create_app({"TESTING": True, "WHEEL_TRUSTED_HOSTS": "truenas.local"})

    def test_trusted_hosts_require_auth_except_health(self):
        from api import create_app

        app = create_app(
            {
                "TESTING": True,
                "WHEEL_TRUSTED_HOSTS": "truenas.local,192.168.1.50:8000",
                "WHEEL_AUTH_TOKEN": "top-secret-token",
            }
        )
        client = app.test_client()

        # /health allows trusted host probe without credentials
        health_resp = client.get("/health", headers={"Host": "truenas.local"})
        self.assertEqual(health_resp.status_code, 200)

        # Untrusted host is still 403
        bad_host = client.get("/api/run", headers={"Host": "evil.example"})
        self.assertEqual(bad_host.status_code, 403)

        # Trusted host without credentials gets 401 Basic challenge
        unauth = client.get("/api/run", headers={"Host": "truenas.local"})
        self.assertEqual(unauth.status_code, 401)
        self.assertIn("Basic", unauth.headers.get("WWW-Authenticate", ""))

        # Valid Basic auth succeeds
        token = base64.b64encode(b"wheel:top-secret-token").decode("ascii")
        authed = client.get(
            "/api/run",
            headers={"Host": "192.168.1.50:8000", "Authorization": f"Basic {token}"},
        )
        self.assertEqual(authed.status_code, 200)

    def test_non_ascii_credentials_are_rejected_without_a_server_error(self):
        from api import create_app

        app = create_app(
            {
                "TESTING": True,
                "WHEEL_TRUSTED_HOSTS": "truenas.local",
                "WHEEL_AUTH_TOKEN": "top-secret-token",
            }
        )
        client = app.test_client()
        basic = base64.b64encode("wheel:café".encode("utf-8")).decode("ascii")

        for header in ("Bearer café", f"Basic {basic}"):
            with self.subTest(header=header):
                response = client.get(
                    "/api/run",
                    headers={"Host": "truenas.local", "Authorization": header},
                )
                # A non-ASCII credential is simply wrong; it must not raise in
                # compare_digest and turn into a 500.
                self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
