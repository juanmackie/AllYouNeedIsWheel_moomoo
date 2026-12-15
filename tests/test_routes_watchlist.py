"""Tests for api/routes/watchlist.py - watchlist API endpoints."""

import os
import tempfile
import unittest

from db.database import OptionsDatabase
from db.sqlite_pool import close_connection_pool


class TestWatchlistRoutes(unittest.TestCase):
    def setUp(self):
        from api import create_app

        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "watchlist.db")
        self.app = create_app({"TESTING": True})
        self.db = OptionsDatabase(self.db_path)
        self.app.config["database"] = self.db
        self.client = self.app.test_client()

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        for name in os.listdir(self.temp_dir):
            os.remove(os.path.join(self.temp_dir, name))
        os.rmdir(self.temp_dir)

    def test_rejects_invalid_symbol(self):
        for bad in ("AA PL", "$AAPL", "A/B", "----", ""):
            with self.subTest(symbol=bad):
                response = self.client.post("/api/watchlist", json={"symbol": bad})
                self.assertEqual(response.status_code, 400)

    def test_adds_valid_symbol(self):
        response = self.client.post("/api/watchlist", json={"symbol": "us.aapl"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["symbol"], "AAPL")


if __name__ == "__main__":
    unittest.main()
