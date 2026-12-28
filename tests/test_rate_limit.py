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

    def test_wait_closes_connection_and_rechecks_replaced_ledger(self):
        limits = rate_limit.Limits(1, 100)
        connections = []
        connect = sqlite3.connect

        def track(*args, **kwargs):
            db = connect(*args, **kwargs)
            connections.append(db)
            return db

        def wait(delay):
            with self.assertRaises(sqlite3.ProgrammingError):
                connections[-1].execute("SELECT 1")
            if len(connections) == 2:
                replacement = self.root / "replacement.sqlite"
                rate_limit.reserve(replacement, limits, 1, float("inf"))
                replacement.replace(self.ledger)

        with patch.object(sqlite3, "connect", track), \
                patch.object(rate_limit.time, "time", side_effect=[100, 110, 150, 160, 210]), \
                patch.object(rate_limit.time, "sleep", side_effect=wait) as sleep:
            rate_limit.reserve(self.ledger, limits, 1, float("inf"))
            rate_limit.reserve(self.ledger, limits, 1, float("inf"))
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [50, 50])

    def test_writer_and_commit_waits_use_remaining_budget(self):
        with patch.object(rate_limit.time, "monotonic", side_effect=[10, 10.125]):
            with rate_limit.quota_transaction(self.ledger, "Test", 10.25, mode="rwc") as db:
                self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone(), (250,))
                statements = []
                db.set_trace_callback(statements.append)
        self.assertIn("PRAGMA busy_timeout = 125", statements)

    def test_expired_transaction_rolls_back_reservation(self):
        limits = rate_limit.Limits(1, 100)
        with patch.object(rate_limit.time, "monotonic", side_effect=[10, 11]):
            with self.assertRaisesRegex(ValueError, "timed out"):
                rate_limit.reserve(self.ledger, limits, 1, 10.5)
        rate_limit.reserve(self.ledger, limits, 1, float("inf"))

    def test_late_wakeup_does_not_consume_quota(self):
        limits = rate_limit.Limits(1, 100)
        with patch.object(rate_limit.time, "time", side_effect=[100, 159, 161, 161]), \
                patch.object(rate_limit.time, "monotonic", return_value=0) as clock, \
                patch.object(rate_limit.time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 3)):
            rate_limit.reserve(self.ledger, limits, 1, 2)
            with self.assertRaisesRegex(ValueError, "timed out"):
                rate_limit.reserve(self.ledger, limits, 1, 2)
            rate_limit.reserve(self.ledger, limits, 1, 4)

    def test_missing_ledger_after_wait_does_not_reset_quota(self):
        limits = rate_limit.Limits(1, 100)
        rate_limit.reserve(self.ledger, limits, 1, float("inf"))
        with patch.object(rate_limit.time, "sleep", side_effect=lambda _: self.ledger.unlink()):
            with self.assertRaisesRegex(sqlite3.Error, "Reserve gateway quota"):
                rate_limit.reserve(self.ledger, limits, 1, float("inf"))
        self.assertFalse(self.ledger.exists())

    def test_quota_only_orders_rows_when_waiting_for_capacity(self):
        limits = rate_limit.Limits(3, 100)
        statements = []
        connect = sqlite3.connect

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(sqlite3, "connect", trace), \
                patch.object(rate_limit.time, "time", side_effect=[100, 110, 120, 130, 170]), \
                patch.object(rate_limit.time, "sleep") as sleep:
            for cost in (20, 30, 50):
                rate_limit.reserve(self.ledger, limits, cost, float("inf"))
            self.assertFalse(any("ORDER BY" in sql for sql in statements))
            rate_limit.reserve(self.ledger, limits, 45, float("inf"))
            sleep.assert_called_once_with(40)
            self.assertEqual(sum("ORDER BY" in sql for sql in statements), 1)

    def test_reported_usage_and_timeout(self):
        limits = rate_limit.Limits(120, 100)
        first = rate_limit.reserve(self.ledger, limits, 80, float("inf"))
        rate_limit.reconcile(self.ledger, first, {"usage": {"total_tokens": 10}})
        rate_limit.reserve(self.ledger, limits, 90, float("inf"))
        with self.assertRaisesRegex(ValueError, "remaining timeout"):
            rate_limit.reserve(self.ledger, limits, 1, rate_limit.time.monotonic() + 1)
        with self.assertRaisesRegex(ValueError, "exceeds tokens_per_minute"):
            rate_limit.reserve(self.ledger, limits, 101, float("inf"))
