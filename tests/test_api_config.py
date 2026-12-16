import os
import unittest
from unittest.mock import MagicMock, patch

from api import _resolve_secret_key, create_app
from api.services.config import get_current_identity


class TestApiConfig(unittest.TestCase):
    def test_create_app_uses_non_static_secret_key(self):
        with patch.dict(os.environ, {}, clear=True), patch("api._register_services"):
            app = create_app({"TESTING": True})

        self.assertNotEqual(app.config["SECRET_KEY"], "dev")
        self.assertTrue(app.config["SECRET_KEY"])

    def test_resolve_secret_key_preserves_explicit_secret(self):
        with patch.dict(os.environ, {"SECRET_KEY": "explicit-secret"}, clear=True):
            self.assertEqual(_resolve_secret_key(), "explicit-secret")


class TestCurrentIdentity(unittest.TestCase):
    """Reads use the configured account, else the identity a refresh resolved."""

    @patch("api.services.config.get_config", return_value={"portfolio_env": "real", "account_id": "ACC-1"})
    def test_configured_account_wins_over_persisted_identity(self, _mock_config):
        from core.wheel_runner import opaque_account_id

        db = MagicMock()
        db.get_portfolio_identity.return_value = "abcdef123456"

        self.assertEqual(get_current_identity(db), ("REAL", opaque_account_id("ACC-1")))

    @patch("api.services.config.get_config", return_value={"portfolio_env": "REAL", "account_id": ""})
    def test_persisted_identity_is_used_without_configured_account(self, _mock_config):
        db = MagicMock()
        db.get_portfolio_identity.return_value = "abcdef123456"

        self.assertEqual(get_current_identity(db), ("REAL", "abcdef123456"))

    @patch("api.services.config.get_config", return_value={"portfolio_env": "REAL", "account_id": ""})
    def test_missing_or_malformed_identity_falls_back_to_empty(self, _mock_config):
        self.assertEqual(get_current_identity(), ("REAL", ""))
        # A non-string value (MagicMock default) is unknown, never coerced.
        self.assertEqual(get_current_identity(MagicMock()), ("REAL", ""))

        db = MagicMock()
        for stored in ("not-hex-1234", None, ""):
            db.get_portfolio_identity.return_value = stored
            self.assertEqual(get_current_identity(db), ("REAL", ""))

        db.get_portfolio_identity.side_effect = RuntimeError("database is locked")
        self.assertEqual(get_current_identity(db), ("REAL", ""))


if __name__ == "__main__":
    unittest.main()
