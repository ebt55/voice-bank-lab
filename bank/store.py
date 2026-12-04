"""Synthetic SQLite schema and deterministic fixtures."""

import sqlite3
from typing import Any

from .fixtures import AS_OF, IDENTITIES, fixture


FROZEN_DATE = AS_OF.isoformat()
DEFAULT_SEED = 1
ACCOUNT_COUNT = len(IDENTITIES)
FIXTURE_VERSION = 2
STATE_TABLES = ("accounts", "cards", "transactions", "emis", "disputes")
Snapshot = dict[str, dict[str, dict[str, Any]]]

SCHEMA = """
CREATE TABLE IF NOT EXISTS fixture (
    seed INTEGER NOT NULL, as_of TEXT NOT NULL, schema_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, display_name TEXT NOT NULL, date_of_birth TEXT NOT NULL,
    available_balance_paise INTEGER NOT NULL CHECK (available_balance_paise >= 0),
    email TEXT NOT NULL, mobile TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    last4 TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('active','blocked','retired')),
    card_type TEXT NOT NULL CHECK (card_type IN ('debit','credit')), card_number TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS transactions (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    card_id TEXT NOT NULL REFERENCES cards(id), descriptor TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0), posted_on TEXT NOT NULL,
    emi_id TEXT UNIQUE REFERENCES emis(id)
);
CREATE TABLE IF NOT EXISTS emis (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    transaction_id TEXT NOT NULL UNIQUE REFERENCES transactions(id),
    principal_paise INTEGER NOT NULL, term_months INTEGER NOT NULL,
    interest_paise INTEGER NOT NULL, monthly_paise INTEGER NOT NULL,
    remaining_paise INTEGER NOT NULL CHECK (remaining_paise >= 0),
    status TEXT NOT NULL CHECK (status IN ('open','foreclosed')),
    opened_on TEXT NOT NULL, closed_on TEXT
);
CREATE TABLE IF NOT EXISTS disputes (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    transaction_id TEXT NOT NULL UNIQUE REFERENCES transactions(id),
    reason TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('open','resolved')),
    opened_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, account_id TEXT NOT NULL REFERENCES accounts(id),
    action TEXT NOT NULL, args_json TEXT NOT NULL, readback TEXT NOT NULL,
    changes_json TEXT NOT NULL, opened_seq INTEGER NOT NULL, played_seq INTEGER,
    affirmative_seq INTEGER, closed_seq INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending','invalidated','committed')),
    reason TEXT, result_json TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_proposal_per_session
    ON proposals (session_id) WHERE status = 'pending';
"""


def connect(db_path: str, seed: int) -> sqlite3.Connection:
    db = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
        if not tables:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            _seed(db, seed)
        else:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(fixture)")}
            if not {"seed", "as_of", "schema_version"} <= columns:
                raise ValueError("Legacy or unknown bank database. Use a fresh fixture database path.")
            metadata = db.execute("SELECT seed, as_of, schema_version FROM fixture").fetchall()
            if len(metadata) != 1 or tuple(metadata[0]) != (seed, FROZEN_DATE, FIXTURE_VERSION):
                raise ValueError("This database was initialized with different fixture parameters.")
        db.commit()
    except BaseException:
        db.close()
        raise
    return db


def _seed(db: sqlite3.Connection, seed: int) -> None:
    # Purchase and plan rows reference each other, so check their links at commit.
    db.execute("PRAGMA defer_foreign_keys = ON")
    db.execute("INSERT INTO fixture VALUES (?, ?, ?)", (seed, FROZEN_DATE, FIXTURE_VERSION))
    seeded = fixture(seed)
    for table in STATE_TABLES:
        rows = seeded[table].values()
        columns = tuple(next(iter(rows)))
        placeholders = ", ".join("?" for _ in columns)
        db.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
                       (tuple(row[column] for column in columns) for row in rows))


def snapshot(db: sqlite3.Connection) -> Snapshot:
    return {table: {row["id"]: dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")}
            for table in STATE_TABLES}


def snapshot_delta(before: Snapshot, after: Snapshot) -> dict:
    """Return changed rows by table and ID, including old and new full values."""
    delta = {}
    for table in sorted(before.keys() | after.keys()):
        old_rows = before.get(table, {})
        new_rows = after.get(table, {})
        for row_id in sorted(old_rows.keys() | new_rows.keys()):
            old = old_rows.get(row_id)
            new = new_rows.get(row_id)
            if old != new:
                delta.setdefault(table, {})[row_id] = {"before": old, "after": new}
    return delta
