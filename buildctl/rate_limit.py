"""Shared rolling one-minute budgets for a local gateway profile."""

from contextlib import contextmanager
from dataclasses import dataclass
import logging
import time
from uuid import uuid4

from .storage import database


logger = logging.getLogger("buildctl.gateway")


@dataclass(frozen=True)
class Limits:
    requests_per_minute: int = 120
    tokens_per_minute: int = 500_000

    def __post_init__(self):
        for field, value in vars(self).items():
            if type(value) is not int or value <= 0:
                raise ValueError(f"gateway {field} must be a positive integer")

    def estimate(self, body: bytes | None):
        if body is None:
            return 0
        size = len(body)
        # Include tool schemas, conversation history and room for the completion.
        return (size + 2) // 3 + min(8192, self.tokens_per_minute // 10)


@contextmanager
def quota_transaction(path, operation, deadline, *, mode="rw"):
    """Bound SQLite writer and commit lock waits by the request budget."""
    def limit_wait(db):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"{operation} timed out for {path}")
        milliseconds = int(min(5.0, remaining) * 1000)
        db.execute(f"PRAGMA busy_timeout = {milliseconds}")

    with database(path, operation, mode=mode) as db, db:
        limit_wait(db)
        db.execute("BEGIN IMMEDIATE")
        yield db
        # Readers may hold a shared lock after we acquired the writer lock.
        limit_wait(db)


def reserve(path, limits, tokens, deadline):
    if tokens > limits.tokens_per_minute:
        raise ValueError(f"Estimated request ({tokens} tokens) exceeds tokens_per_minute "
                         f"({limits.tokens_per_minute}). Reduce the prompt or tool output.")
    request_id = uuid4().hex
    mode = "rwc"
    while True:
        # Release the connection before waiting. Other runs may reserve quota
        # or the ledger may be replaced before the next capacity check.
        with quota_transaction(path, "Reserve gateway quota", deadline, mode=mode) as db:
            if mode == "rwc":
                db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, started REAL, tokens INTEGER)")
                db.execute("CREATE INDEX IF NOT EXISTS requests_started ON requests(started)")
            now = time.time()
            db.execute("DELETE FROM requests WHERE started <= ?", (now - 60,))
            count, total = db.execute("SELECT COUNT(*), COALESCE(SUM(tokens), 0) FROM requests").fetchone()
            total += tokens
            count += 1
            if count <= limits.requests_per_minute and total <= limits.tokens_per_minute:
                db.execute("INSERT INTO requests VALUES (?, ?, ?)", (request_id, now, tokens))
                logger.debug("Rolling budget requests=%d/%d tokens=%d/%d reserved=%d",
                             count, limits.requests_per_minute, total, limits.tokens_per_minute, tokens)
                return request_id
            # Only a blocked reservation needs the expiry order.
            for started, cost in db.execute("SELECT started, tokens FROM requests ORDER BY started"):
                total -= cost
                count -= 1
                if count <= limits.requests_per_minute and total <= limits.tokens_per_minute:
                    break
            delay = started + 60 - now
        if delay >= deadline - time.monotonic():
            raise ValueError(f"Gateway rate limit requires a {delay:.1f}s wait beyond the remaining timeout")
        logger.debug("Waiting %.2fs for gateway rate limit", delay)
        # A missing ledger after a wait must not silently reset shared usage.
        mode = "rw"
        time.sleep(delay)


def reconcile(path, request_id, data, *, deadline=float("inf")):
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return
    actual = usage.get("total_tokens")
    if type(actual) is not int or actual <= 0:
        return
    with quota_transaction(path, "Record gateway usage", deadline) as db:
        db.execute("UPDATE requests SET tokens = ? WHERE id = ?", (actual, request_id))
    logger.debug("Gateway reported usage=%d tokens", actual)
