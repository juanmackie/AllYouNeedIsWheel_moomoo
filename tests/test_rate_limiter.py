"""
Tests for rate_limiter module.
"""

import threading
import unittest
from unittest.mock import patch

from core.rate_limiter import RateLimiter


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start
        self._lock = threading.Lock()

    def time(self):
        with self._lock:
            return self.now

    def sleep(self, seconds):
        with self._lock:
            self.now += seconds


class TestRateLimiter(unittest.TestCase):
    def test_basic_rate_limit(self):
        """Test that rate limiter enforces max requests per window."""
        clock = FakeClock()
        with (
            patch("core.rate_limiter.time.time", side_effect=clock.time),
            patch("core.rate_limiter.time.sleep", side_effect=clock.sleep),
        ):
            limiter = RateLimiter(max_requests_per_window=2, rate_limit_window=10)
            # First two requests should pass immediately.
            limiter.check_rate_limit()
            limiter.check_rate_limit()
            # Third request should reserve a future slot without blocking the test.
            limiter.check_rate_limit()
            stats = limiter.get_stats()

        self.assertEqual(stats["api_calls_count"], 3)
        self.assertGreater(stats["rate_limit_waits"], 0)

    def test_burst_detection(self):
        """Test burst detection triggers extra cooldown."""
        clock = FakeClock()
        with (
            patch("core.rate_limiter.time.time", side_effect=clock.time),
            patch("core.rate_limiter.time.sleep", side_effect=clock.sleep),
        ):
            limiter = RateLimiter(max_requests_per_window=10, rate_limit_window=30, burst_threshold=2, burst_window=5)
            # Simulate burst: make two requests within burst_window.
            limiter.check_rate_limit()
            clock.sleep(0.1)
            limiter.check_rate_limit()
            # Third request should trigger burst detection.
            limiter.check_rate_limit()
            stats = limiter.get_stats()

        self.assertGreater(stats["rate_limit_waits"], 0)

    def test_window_paced_limiter_is_not_slowed_by_a_redundant_burst_cooldown(self):
        """A burst rule equal to the quota adds only delay; the sliding window already enforces it.

        OpenD allows 10 option-chain requests per 30 s. When each chain call takes
        about 2.95 s, ten requests land just inside one window; a burst threshold
        and window equal to the quota then added a 5 s cooldown on top of a 2.5 s
        window wait and stretched a 67-symbol cold discovery from ~204 s to ~228 s.
        """
        clock = FakeClock()
        with (
            patch("core.rate_limiter.time.time", side_effect=clock.time),
            patch("core.rate_limiter.time.sleep", side_effect=clock.sleep),
        ):
            limiter = RateLimiter(
                max_requests_per_window=10,
                rate_limit_window=30,
                burst_threshold=10,
                burst_window=30,
                min_request_spacing=0.1,
            )
            starts = []
            for _ in range(67):
                limiter.check_rate_limit()
                starts.append(clock.time())
                clock.sleep(2.95)

        # The OpenD quota is never exceeded: any 11 consecutive requests span more than 30 s.
        for i in range(len(starts) - 10):
            self.assertGreater(starts[i + 10] - starts[i], 30.0)
        # The window alone paces the scan (~204 s); stacked cooldowns took ~228 s.
        self.assertLess(clock.time(), 210.0)

    def test_burst_rule_stays_active_when_it_is_stricter_than_the_window(self):
        limiter = RateLimiter(max_requests_per_window=10, rate_limit_window=30, burst_threshold=2, burst_window=5)

        self.assertTrue(limiter._burst_rule_applies())
        self.assertFalse(
            RateLimiter(
                max_requests_per_window=10, rate_limit_window=30, burst_threshold=10, burst_window=30
            )._burst_rule_applies()
        )

    def test_thread_safety(self):
        """Test that rate limiter is thread-safe."""
        clock = FakeClock()
        with (
            patch("core.rate_limiter.time.time", side_effect=clock.time),
            patch("core.rate_limiter.time.sleep", side_effect=clock.sleep),
        ):
            limiter = RateLimiter(max_requests_per_window=5, rate_limit_window=10)
            errors = []

            def worker():
                try:
                    for _ in range(10):
                        limiter.check_rate_limit()
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=worker) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            stats = limiter.get_stats()

        self.assertEqual(len(errors), 0, f"Errors occurred: {errors}")
        self.assertEqual(stats["api_calls_count"], 50)

    def test_adaptive_quota_restores_after_clean_window(self):
        """A provider limit halves the quota until one clean window passes."""
        clock = FakeClock()
        with (
            patch("core.rate_limiter.time.time", side_effect=clock.time),
            patch("core.rate_limiter.time.sleep", side_effect=clock.sleep),
        ):
            limiter = RateLimiter(
                max_requests_per_window=8,
                rate_limit_window=30,
                min_request_spacing=1,
            )
            limiter.record_rate_limit("quota exceeded")
            adapted = limiter.get_stats()
            self.assertEqual(adapted["max_requests_per_window"], 4)
            self.assertTrue(adapted["adapted"])
            self.assertEqual(adapted["rate_limit_events"], 1)

            clock.sleep(30)
            restored = limiter.get_stats()
            self.assertTrue(restored["adapted"])
            limiter.check_rate_limit()
            restored = limiter.get_stats()

        self.assertEqual(restored["max_requests_per_window"], 8)
        self.assertFalse(restored["adapted"])
        self.assertEqual(restored["min_request_spacing"], 1.0)

    def test_get_stats(self):
        """Test stats return correct structure."""
        limiter = RateLimiter()
        stats = limiter.get_stats()
        self.assertIn("api_calls_count", stats)
        self.assertIn("rate_limit_waits", stats)
        self.assertIn("current_queue_length", stats)
        self.assertIn("max_requests_per_window", stats)
        self.assertIn("rate_limit_window", stats)
        self.assertIn("configured_max_requests_per_window", stats)
        self.assertIn("min_request_spacing", stats)


if __name__ == "__main__":
    unittest.main()
