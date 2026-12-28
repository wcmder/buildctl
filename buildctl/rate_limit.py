"""Shared rolling one-minute budgets for a local gateway profile."""

from dataclasses import dataclass
import json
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

    def estimate(self, payload):
        if payload is None:
            return 0
        size = len(json.dumps(payload, ensure_ascii=False).encode())
        # Include tool schemas, conversation history and room for the completion.
        return (size + 2) // 3 + min(8192, self.tokens_per_minute // 10)


def reserve(path, limits, tokens, deadline):
    if tokens > limits.tokens_per_minute:
        raise ValueError(f"Estimated request ({tokens} tokens) exceeds tokens_per_minute "
                         f"({limits.tokens_per_minute}). Reduce the prompt or tool output.")
    request_id = uuid4().hex
    with database(path, "Reserve gateway quota", mode="rwc") as db:
        db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, started REAL, tokens INTEGER)")
        while True:
            with db:
                db.execute("BEGIN IMMEDIATE")
                now = time.time()
                db.execute("DELETE FROM requests WHERE started <= ?", (now - 60,))
                rows = db.execute("SELECT started, tokens FROM requests ORDER BY started").fetchall()
                total = sum(cost for _, cost in rows) + tokens
                count = len(rows) + 1
                if count <= limits.requests_per_minute and total <= limits.tokens_per_minute:
                    db.execute("INSERT INTO requests VALUES (?, ?, ?)", (request_id, now, tokens))
                    logger.debug("Rolling budget requests=%d/%d tokens=%d/%d reserved=%d",
                                 count, limits.requests_per_minute, total, limits.tokens_per_minute, tokens)
                    return request_id
                for started, cost in rows:
                    total -= cost
                    count -= 1
                    if count <= limits.requests_per_minute and total <= limits.tokens_per_minute:
                        break
                delay = started + 60 - now
            if delay >= deadline - time.monotonic():
                raise ValueError(f"Gateway rate limit requires a {delay:.1f}s wait beyond the remaining timeout")
            logger.debug("Waiting %.2fs for gateway rate limit", delay)
            time.sleep(delay)


def reconcile(path, request_id, data):
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return
    actual = usage.get("total_tokens")
    if type(actual) is not int or actual <= 0:
        return
    with database(path, "Record gateway usage") as db, db:
        db.execute("UPDATE requests SET tokens = ? WHERE id = ?", (actual, request_id))
    logger.debug("Gateway reported usage=%d tokens", actual)
