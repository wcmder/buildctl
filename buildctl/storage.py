"""Short-lived SQLite connections for workflow state and gateway accounting."""

from contextlib import closing, contextmanager
import sqlite3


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


def read_state(path):
    with database(path, "Read workflow state", mode="ro") as db:
        row = db.execute("SELECT stage, attempt, detail FROM state").fetchone()
        if row is None:
            raise sqlite3.DatabaseError(f"Missing workflow state in {path}")
        return row


def check_state_writable(path):
    # Exercise SQLite's journal creation too. Closing rolls back the probe.
    with database(path, "Check workflow state writability") as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE state SET detail = NULL")
        db.rollback()
