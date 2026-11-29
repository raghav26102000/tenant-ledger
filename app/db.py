import hashlib
import os
import secrets
import sqlite3
from contextlib import contextmanager

DB_PATH = os.environ.get("LEDGER_DB", "ledger.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS api_keys (
  key_hash TEXT PRIMARY KEY,
  firm_id INTEGER NOT NULL REFERENCES firms(id),
  role TEXT NOT NULL CHECK (role IN ('write','read','support')),
  label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  firm_id INTEGER NOT NULL REFERENCES firms(id),
  client_ref TEXT NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('deposit','withdrawal','fee','reversal')),
  amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
  signed_minor INTEGER NOT NULL CHECK (signed_minor != 0),
  currency TEXT NOT NULL,
  effective_date TEXT NOT NULL,
  external_id TEXT,
  memo TEXT,
  reverses_id INTEGER REFERENCES transactions(id),
  flags TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_txn_external
  ON transactions(firm_id, external_id) WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_txn_reverses
  ON transactions(reverses_id) WHERE reverses_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_txn_client
  ON transactions(firm_id, client_ref, currency, effective_date);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  firm_id INTEGER NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL,
  at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TRIGGER IF NOT EXISTS txn_no_update BEFORE UPDATE ON transactions
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS txn_no_delete BEFORE DELETE ON transactions
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx():
    """BEGIN IMMEDIATE takes the write lock up front, so check-then-insert
    (balance checks, duplicate checks) cannot interleave with another writer."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def read_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_key(firm: str, role: str, label: str) -> str:
    raw = secrets.token_urlsafe(32)
    conn = connect()
    try:
        conn.execute("INSERT OR IGNORE INTO firms(name) VALUES (?)", (firm,))
        fid = conn.execute("SELECT id FROM firms WHERE name=?", (firm,)).fetchone()[0]
        conn.execute("INSERT INTO api_keys VALUES (?,?,?,?)", (hash_key(raw), fid, role, label))
    finally:
        conn.close()
    return raw