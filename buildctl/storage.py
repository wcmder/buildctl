"""Short-lived SQLite connections for workflow state and gateway accounting."""

from contextlib import closing, contextmanager
import sqlite3
from typing import NamedTuple

from .verification import CheckoutIdentity


ACTIVE_STAGES = {"research", "plan", "build", "collect", "verify", "execute", "validate", "review", "followup"}
CHECKPOINT_STAGES = ACTIVE_STAGES | {"complete", "blocked"}


class Checkpoint(NamedTuple):
    stage: str
    attempt: int
    detail: str
    research_owner: int | None
    plan_owner: int | None
    first_stage: str
    restricted: bool
    authorized_identity: CheckoutIdentity | None
    artifact_digest: str | None
    verification_digest: str | None
    validation_digest: str | None
    plan_digest: str | None


class Execution(NamedTuple):
    attempt: int
    outcome: str
    identity: CheckoutIdentity


@contextmanager
def database(path, operation, *, mode="rw"):
    """Do not recreate missing state on resume or keep files open across agents."""
    uri = path.absolute().as_uri() + "?mode=" + mode
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            yield connection
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorname", "SQLITE_ERROR")
        hint = ""
        if code.startswith(("SQLITE_READONLY", "SQLITE_CANTOPEN")) or "readonly" in str(error).lower():
            hint = (f" Check that the database and its directory ({path.parent}) are writable "
                    "and that the file has not been moved or replaced.")
        raise sqlite3.OperationalError(f"{operation} failed for {path} ({code}): {error}.{hint}") from error


def initialize_state(path):
    with database(path, "Initialize workflow state", mode="rwc") as db, db:
        db.execute("BEGIN")
        db.execute("""CREATE TABLE origins (
            attempt INTEGER PRIMARY KEY, manual INTEGER NOT NULL CHECK(manual IN (0,1)),
            first_stage TEXT NOT NULL, restricted INTEGER NOT NULL CHECK(restricted IN (0,1)),
            blocked_at TEXT, route_digest TEXT, artifact_digest TEXT, verification_digest TEXT, validation_digest TEXT, plan_digest TEXT
        )""")
        db.execute("INSERT INTO origins (attempt, manual, first_stage, restricted) VALUES (1, 0, 'research', 0)")
        db.execute("""CREATE TABLE executions (
            attempt INTEGER PRIMARY KEY, dispatched INTEGER NOT NULL CHECK(dispatched IN (0,1)),
            outcome TEXT NOT NULL CHECK(outcome IN ('UNKNOWN','SUCCEEDED','FAILED','RETRYABLE')),
            tree TEXT NOT NULL, digest TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE state (
            stage TEXT, attempt INTEGER, detail TEXT, research_owner INTEGER, plan_owner INTEGER,
            authorized_tree TEXT, authorized_digest TEXT
        )""")
        db.execute("INSERT INTO state (stage, attempt, detail) VALUES ('research', 1, '')")


def checkpoint(path, stage, attempt, detail="", *, execution=None, restricted=None, authorization=None,
               route_digest=None, artifact_digest=None, verification_digest=None, validation_digest=None, plan_digest=None):
    """Commit the destination, report owners and execution intent in one transaction."""
    with database(path, f"Save {stage} checkpoint for attempt {attempt}") as db, db:
        db.execute("BEGIN IMMEDIATE")
        prior, number, held, tree, digest = db.execute(
            "SELECT stage, attempt, restricted, authorized_tree, authorized_digest "
            "FROM state JOIN origins USING (attempt)"
        ).fetchone()
        if attempt == number + 1:
            origin = prior
            manual = prior in {"complete", "blocked"}
            if prior == "blocked" and route_digest is not None:
                saved = db.execute("SELECT route_digest, blocked_at FROM origins WHERE attempt = ? AND blocked_at IN ('review','followup')",
                                   (number,)).fetchone()
                if not saved or saved[0] != route_digest or stage not in {"build", "plan", "research", "validate"}:
                    raise ValueError("Budget continuation requires the committed review decision")
                origin = saved[1]
                manual = False
            if manual != (restricted is not None):
                raise ValueError("Attempt origin disagrees with the committed stage")
            # Goal reassessment can request more work but cannot grant a new live write.
            if origin == "followup":
                restricted = True
            db.execute("""
                INSERT INTO origins (attempt, manual, first_stage, restricted)
                SELECT ?, ?, ?, COALESCE(?, restricted) FROM origins WHERE attempt = ?
            """, (attempt, manual, stage, restricted, number))
        elif attempt != number:
            raise ValueError("Attempt must continue or advance by one")
        if (stage == "complete") != (artifact_digest is not None):
            raise ValueError("Completion requires an accepted artifact digest")
        if prior in {"review", "followup"}:
            if (stage in {"complete", "blocked", "followup"} or attempt != number) and route_digest is None:
                raise ValueError("Review transition requires a committed route digest")
            if route_digest is not None:
                db.execute("UPDATE origins SET route_digest = ?, artifact_digest = ? WHERE attempt = ?",
                           (route_digest, artifact_digest, number))
        if verification_digest is not None or stage == "verify":
            db.execute("UPDATE origins SET verification_digest = ? WHERE attempt = ?",
                       (verification_digest, attempt))
        if validation_digest is not None or stage == "validate":
            db.execute("UPDATE origins SET validation_digest = ? WHERE attempt = ?",
                       (validation_digest, attempt))
        if prior == "plan" and (stage != "plan" or plan_digest is not None):
            if plan_digest is None:
                raise ValueError("Plan transition requires a committed handoff digest")
            db.execute("UPDATE origins SET plan_digest = ? WHERE attempt = ?", (plan_digest, number))
        if stage == "blocked":
            db.execute("UPDATE origins SET blocked_at = ? WHERE attempt = ?", (prior, attempt))
        if (stage == "execute") != (authorization is not None):
            raise ValueError("Execute checkpoint requires a verified checkout identity")
        dispatched = prior == "execute" and stage == "validate"
        if dispatched and held:
            raise ValueError("Restricted attempts cannot reserve live execution")
        if dispatched and (execution is None or execution[0] != "UNKNOWN"):
            raise ValueError("Executor requires an UNKNOWN checkpoint")
        if dispatched and execution[1] != CheckoutIdentity(tree, digest):
            raise ValueError("Execution reservation conflicts with the authorized checkout identity")
        if execution is not None:
            outcome, identity = execution
            db.execute("INSERT INTO executions VALUES (?, ?, ?, ?, ?)",
                       (attempt, dispatched, outcome, identity.tree, identity.digest))
        updated = db.execute("""
            UPDATE state SET
                research_owner = CASE WHEN stage = 'research' THEN attempt ELSE research_owner END,
                plan_owner = CASE WHEN stage = 'plan' THEN attempt ELSE plan_owner END,
                stage = ?, attempt = ?, detail = ?, authorized_tree = ?, authorized_digest = ?
        """, (stage, attempt, detail, *(authorization or (None, None))))
        if updated.rowcount != 1:
            raise sqlite3.DatabaseError("Expected exactly one workflow state row")


def blocked_at(path, number):
    with database(path, "Read blocker origin", mode="ro") as db:
        return db.execute("SELECT blocked_at FROM origins WHERE attempt = ?", (number,)).fetchone()[0]


def require_readback(path, attempt):
    with database(path, "Require fresh readback") as db, db:
        db.execute("UPDATE executions SET outcome = 'UNKNOWN' WHERE attempt = ?", (attempt,))


def record_error(path, stage, attempt, message):
    with database(path, f"Record {stage} error") as db, db:
        db.execute("UPDATE state SET detail = ? WHERE stage = ? AND attempt = ?", (message, stage, attempt))


def read_state(path):
    return read_checkpoint(path)[:3]


def read_checkpoint(path):
    with database(path, "Read workflow state", mode="ro") as db:
        rows = db.execute("""
            SELECT stage, attempt, detail, research_owner, plan_owner, first_stage, restricted,
                   authorized_tree, authorized_digest, artifact_digest, verification_digest, validation_digest,
                   (SELECT owner.plan_digest FROM origins AS owner WHERE owner.attempt = state.plan_owner)
            FROM state LEFT JOIN origins USING (attempt)
        """).fetchmany(2)
        if len(rows) != 1:
            raise sqlite3.DatabaseError(f"Expected exactly one workflow state row in {path}")
        row = rows[0]
        stage, attempt, detail, research, plan, first_stage, restricted = row[:7]
        if stage not in CHECKPOINT_STAGES:
            raise ValueError(f"Invalid checkpoint stage in {path}")
        if type(attempt) is not int or attempt < 1 or first_stage not in ACTIVE_STAGES or restricted not in (0, 1):
            raise ValueError(f"Invalid checkpoint attempt or missing origin in {path}")
        if not isinstance(detail, str) or any(
                owner is not None and (type(owner) is not int or not 1 <= owner <= attempt)
                for owner in (research, plan)):
            raise ValueError(f"Invalid checkpoint detail or report owner in {path}")
        authorization = CheckoutIdentity(*row[-6:-4]) if all(row[-6:-4]) else None
        return Checkpoint(*row[:-6], authorization, *row[-4:])


def read_origins(path, attempt):
    with database(path, "Read attempt origins", mode="ro") as db:
        rows = db.execute("SELECT attempt, manual, first_stage FROM origins ORDER BY attempt").fetchall()
    if len(rows) != attempt or any(n != row[0] for n, row in enumerate(rows, 1)):
        raise ValueError(f"Incomplete attempt history in {path}")
    return {n: stage for n, manual, stage in rows if manual}


def attempt_verification(path, attempt):
    with database(path, "Read committed verification", mode="ro") as db:
        return db.execute("SELECT verification_digest FROM origins WHERE attempt = ?", (attempt,)).fetchone()[0]


def attempt_validation(path, attempt):
    with database(path, "Read committed validation", mode="ro") as db:
        return db.execute("SELECT validation_digest FROM origins WHERE attempt = ?", (attempt,)).fetchone()[0]


def route_history(path, through):
    with database(path, "Read committed routing history", mode="ro") as db:
        rows = db.execute(
            "SELECT attempt, manual, first_stage, route_digest FROM origins WHERE attempt <= ?", (through,)
        ).fetchall()
    return {number: (manual, stage, digest) for number, manual, stage, digest in rows}


def latest_execution(path, through):
    """Include inherited execution evidence, even if its files have disappeared."""
    with database(path, "Read execution history", mode="ro") as db:
        row = db.execute("""
            SELECT attempt, outcome, tree, digest FROM executions
            WHERE attempt <= ? ORDER BY attempt DESC LIMIT 1
        """, (through,)).fetchone()
    return Execution(row[0], row[1], CheckoutIdentity(*row[2:])) if row else None


def record_execution_result(path, attempt, outcome):
    with database(path, "Record execution result") as db, db:
        updated = db.execute("""
            UPDATE executions SET outcome = ?
            WHERE attempt = ? AND dispatched = 1 AND outcome = 'UNKNOWN'
        """, (outcome, attempt))
        if updated.rowcount != 1:
            raise sqlite3.DatabaseError("Missing pending execution checkpoint")


def check_state_writable(path):
    # Exercise SQLite's journal creation too. Closing rolls back the probe.
    with database(path, "Check workflow state writability") as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE state SET detail = NULL")
        db.rollback()
