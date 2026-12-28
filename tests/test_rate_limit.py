import json
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buildctl import gateway, rate_limit


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = self.root / "office.usage.sqlite"

    def test_profile_limits(self):
        self.enterContext(patch.object(gateway, "GATEWAYS", self.root))
        path = self.root / "office.json"
        config = {"base_url": "https://example.org"}
        path.write_text(json.dumps(config))
        self.assertEqual(gateway.profile("office")[4], rate_limit.Limits(120, 500000))
        config.update(requests_per_minute=2, tokens_per_minute=300)
        path.write_text(json.dumps(config))
        self.assertEqual(gateway.profile("office")[4], rate_limit.Limits(2, 300))
        for key in ("requests_per_minute", "tokens_per_minute"):
            for bad in (True, 0, -1, "120", 1.5):
                path.write_text(json.dumps({**config, key: bad}))
                with self.assertRaisesRegex(ValueError, key):
                    gateway.profile("office")

    def test_readonly_ledger_identifies_file_and_operation(self):
        limits = rate_limit.Limits()
        request = rate_limit.reserve(self.ledger, limits, 100, float("inf"))
        connect = sqlite3.connect
        def readonly(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA query_only = ON")
            return db
        with patch.object(sqlite3, "connect", readonly):
            with self.assertRaisesRegex(sqlite3.Error, "Reserve gateway quota.*office.usage.sqlite.*SQLITE_READONLY"):
                rate_limit.reserve(self.ledger, limits, 100, float("inf"))
            with self.assertRaisesRegex(sqlite3.Error, "Record gateway usage.*office.usage.sqlite.*SQLITE_READONLY"):
                rate_limit.reconcile(self.ledger, request, {"usage": {"total_tokens": 10}})

    def test_rolling_requests_across_connections(self):
        limits = rate_limit.Limits(2, 100)
        with patch.object(rate_limit.time, "time", side_effect=[100, 110, 120, 160]), \
                patch.object(rate_limit.time, "sleep") as sleep:
            for _ in range(3):
                rate_limit.reserve(self.ledger, limits, 1, float("inf"))
            sleep.assert_called_once_with(40)

    def test_reported_usage_and_timeout(self):
        limits = rate_limit.Limits(120, 100)
        first = rate_limit.reserve(self.ledger, limits, 80, float("inf"))
        rate_limit.reconcile(self.ledger, first, {"usage": {"total_tokens": 10}})
        rate_limit.reserve(self.ledger, limits, 90, float("inf"))
        with self.assertRaisesRegex(ValueError, "remaining timeout"):
            rate_limit.reserve(self.ledger, limits, 1, rate_limit.time.monotonic() + 1)
        with self.assertRaisesRegex(ValueError, "exceeds tokens_per_minute"):
            rate_limit.reserve(self.ledger, limits, 101, float("inf"))
