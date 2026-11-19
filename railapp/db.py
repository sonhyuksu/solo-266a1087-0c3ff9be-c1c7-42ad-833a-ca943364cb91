"""SQLite access helpers and schema."""

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import domain

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    downstream    TEXT PRIMARY KEY,
    columns_json  TEXT NOT NULL,
    fingerprint   TEXT NOT NULL,
    version       INTEGER NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS days (
    day          TEXT PRIMARY KEY,
    current_rev  INTEGER NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publications (
    day                    TEXT NOT NULL,
    rev                    INTEGER NOT NULL,
    original_name          TEXT NOT NULL,
    original_size          INTEGER NOT NULL,
    original_sha256        TEXT NOT NULL,
    settlement_sha256      TEXT NOT NULL,
    settlement_size        INTEGER NOT NULL,
    ridership_sha256       TEXT NOT NULL,
    ridership_size         INTEGER NOT NULL,
    settlement_fingerprint TEXT NOT NULL,
    ridership_fingerprint  TEXT NOT NULL,
    settlement_version     INTEGER NOT NULL,
    ridership_version      INTEGER NOT NULL,
    settlement_columns     TEXT NOT NULL,
    ridership_columns      TEXT NOT NULL,
    row_count              INTEGER NOT NULL,
    created_at             TEXT NOT NULL,
    PRIMARY KEY (day, rev)
);

CREATE TABLE IF NOT EXISTS previews (
    id                     TEXT PRIMARY KEY,
    day                    TEXT NOT NULL,
    base_rev               INTEGER NOT NULL,
    settlement_version     INTEGER NOT NULL,
    ridership_version      INTEGER NOT NULL,
    original_name          TEXT NOT NULL,
    original_size          INTEGER NOT NULL,
    original_sha256        TEXT NOT NULL,
    result_json            TEXT NOT NULL,
    convertible            INTEGER NOT NULL,
    created_at             TEXT NOT NULL,
    expires_at             TEXT NOT NULL,
    consumed_at            TEXT
);

-- A rehearsal freezes a candidate settlement contract together with the
-- settlement contract version it started from.  Verification results are kept
-- per selected day; the current day revision decides whether a stored result
-- is still valid (see railapp.rehearsal).
CREATE TABLE IF NOT EXISTS rehearsals (
    id                          TEXT PRIMARY KEY,
    candidate_columns           TEXT NOT NULL,
    candidate_fingerprint       TEXT NOT NULL,
    base_settlement_version     INTEGER NOT NULL,
    base_settlement_fingerprint TEXT NOT NULL,
    created_at                  TEXT NOT NULL,
    enabled_at                  TEXT,
    enabled_version             INTEGER
);

CREATE TABLE IF NOT EXISTS rehearsal_days (
    rehearsal_id      TEXT NOT NULL REFERENCES rehearsals(id) ON DELETE CASCADE,
    day               TEXT NOT NULL,
    state             TEXT NOT NULL,
    verified_rev      INTEGER,
    missing_columns   TEXT NOT NULL DEFAULT '[]',
    issues_json       TEXT NOT NULL DEFAULT '[]',
    issue_count       INTEGER NOT NULL DEFAULT 0,
    bad_row_count     INTEGER NOT NULL DEFAULT 0,
    row_count         INTEGER,
    issues_truncated  INTEGER NOT NULL DEFAULT 0,
    error             TEXT,
    verified_at       TEXT,
    PRIMARY KEY (rehearsal_id, day)
);

CREATE INDEX IF NOT EXISTS idx_publications_day ON publications(day, rev);
CREATE INDEX IF NOT EXISTS idx_previews_expiry ON previews(expires_at);
CREATE INDEX IF NOT EXISTS idx_rehearsal_days_day ON rehearsal_days(day);
"""

PREVIEW_TTL_SECONDS = 2 * 60 * 60


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


def connect(path):
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextmanager
def transaction(conn, *, immediate=False):
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_db(conn):
    conn.executescript(SCHEMA)
    now = iso(utcnow())
    for downstream in domain.DOWNSTREAM_ORDER:
        columns = domain.DEFAULT_CONTRACTS[downstream]
        conn.execute(
            "INSERT OR IGNORE INTO contracts VALUES (?, ?, ?, ?, ?)",
            (
                downstream,
                json.dumps(columns, ensure_ascii=False),
                domain.fingerprint(columns),
                1,
                now,
            ),
        )


def get_contract(conn, downstream):
    row = conn.execute(
        """SELECT downstream, columns_json, fingerprint, version, updated_at
           FROM contracts WHERE downstream = ?""",
        (downstream,),
    ).fetchone()
    if row is None:
        return None
    return {
        "downstream": row["downstream"],
        "columns": json.loads(row["columns_json"]),
        "fingerprint": row["fingerprint"],
        "version": int(row["version"]),
        "updated_at": row["updated_at"],
    }


def get_contracts(conn):
    return {name: get_contract(conn, name) for name in domain.DOWNSTREAM_ORDER}


def update_contract(conn, downstream, columns):
    """Replace a contract and bump its version.  Never touches publications.

    A no-op edit (identical canonical columns) does not bump the version, so
    it cannot invalidate previews that are still pending confirmation.
    """
    fp = domain.fingerprint(columns)
    current = get_contract(conn, downstream)
    if current is not None and current["fingerprint"] == fp:
        return current
    conn.execute(
        """UPDATE contracts
           SET columns_json = ?, fingerprint = ?, version = version + 1, updated_at = ?
           WHERE downstream = ?""",
        (json.dumps(columns, ensure_ascii=False), fp, iso(utcnow()), downstream),
    )
    return get_contract(conn, downstream)


def day_revision(conn, day):
    row = conn.execute("SELECT current_rev FROM days WHERE day = ?", (day,)).fetchone()
    return int(row["current_rev"]) if row else 0


def get_publication(conn, day, rev):
    row = conn.execute(
        "SELECT * FROM publications WHERE day = ? AND rev = ?", (day, rev)
    ).fetchone()
    return dict(row) if row else None


def list_publications(conn, day, limit=200):
    rows = conn.execute(
        "SELECT * FROM publications WHERE day = ? ORDER BY rev DESC LIMIT ?", (day, limit)
    ).fetchall()
    return [dict(r) for r in rows]


def list_days(conn, limit=200):
    rows = conn.execute(
        """SELECT d.day, d.current_rev, d.updated_at,
                  (SELECT count(*) FROM publications p WHERE p.day = d.day) AS revision_count
           FROM days d ORDER BY d.day DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_preview(conn, *, preview_id, day, base_rev, contract_versions,
                   original_name, original_size, original_sha256, result,
                   convertible):
    now = utcnow()
    expires = now + timedelta(seconds=PREVIEW_TTL_SECONDS)
    conn.execute(
        """INSERT INTO previews (id, day, base_rev, settlement_version,
                                 ridership_version, original_name, original_size,
                                 original_sha256, result_json, convertible,
                                 created_at, expires_at, consumed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
        (
            preview_id,
            day,
            base_rev,
            contract_versions["settlement"],
            contract_versions["ridership"],
            original_name,
            original_size,
            original_sha256,
            json.dumps(result, ensure_ascii=False),
            1 if convertible else 0,
            iso(now),
            iso(expires),
        ),
    )
    return iso(expires)


def get_preview(conn, preview_id):
    row = conn.execute("SELECT * FROM previews WHERE id = ?", (preview_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["result"] = json.loads(item.pop("result_json"))
    return item


def delete_preview(conn, preview_id):
    conn.execute("DELETE FROM previews WHERE id = ?", (preview_id,))


def purge_expired_previews(conn, now=None):
    now = now or utcnow()
    rows = conn.execute(
        "SELECT id FROM previews WHERE expires_at < ?", (iso(now),)
    ).fetchall()
    ids = [r["id"] for r in rows]
    if ids:
        conn.executemany("DELETE FROM previews WHERE id = ?", [(i,) for i in ids])
    return ids


def wait_for_write_lock(conn, attempts=200, delay=0.05):
    """Best-effort helper used by tests to serialise around a busy database."""
    for _ in range(attempts):
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
            return
        except sqlite3.OperationalError:
            time.sleep(delay)
    raise sqlite3.OperationalError("database is locked")


# ----------------------------------------------------------------------
# rehearsal (candidate settlement contract)
# ----------------------------------------------------------------------
def create_rehearsal(conn, *, rehearsal_id, columns, base_settlement):
    conn.execute(
        """INSERT INTO rehearsals (id, candidate_columns, candidate_fingerprint,
                                   base_settlement_version, base_settlement_fingerprint,
                                   created_at, enabled_at, enabled_version)
           VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)""",
        (
            rehearsal_id,
            json.dumps(columns, ensure_ascii=False),
            domain.fingerprint(columns),
            base_settlement["version"],
            base_settlement["fingerprint"],
            iso(utcnow()),
        ),
    )


def set_rehearsal_day(conn, rehearsal_id, day, result):
    missing = result.get("missing_columns") or []
    issues = result.get("issues") or []
    conn.execute(
        """INSERT INTO rehearsal_days
           (rehearsal_id, day, state, verified_rev, missing_columns, issues_json,
            issue_count, bad_row_count, row_count, issues_truncated, error, verified_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(rehearsal_id, day) DO UPDATE SET
               state = excluded.state,
               verified_rev = excluded.verified_rev,
               missing_columns = excluded.missing_columns,
               issues_json = excluded.issues_json,
               issue_count = excluded.issue_count,
               bad_row_count = excluded.bad_row_count,
               row_count = excluded.row_count,
               issues_truncated = excluded.issues_truncated,
               error = excluded.error,
               verified_at = excluded.verified_at""",
        (
            rehearsal_id,
            day,
            result["state"],
            result.get("verified_rev"),
            json.dumps(missing, ensure_ascii=False),
            json.dumps(issues, ensure_ascii=False),
            result.get("issue_count", len(issues)),
            result.get("bad_row_count", 0),
            result.get("row_count"),
            1 if result.get("issues_truncated") else 0,
            result.get("error"),
            iso(utcnow()),
        ),
    )


def list_rehearsals(conn):
    rows = conn.execute("SELECT * FROM rehearsals ORDER BY created_at DESC, id").fetchall()
    return [dict(r) for r in rows]


def get_rehearsal(conn, rehearsal_id):
    row = conn.execute("SELECT * FROM rehearsals WHERE id = ?", (rehearsal_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["candidate_columns"] = json.loads(item["candidate_columns"])
    return item


def list_rehearsal_days(conn, rehearsal_id):
    rows = conn.execute(
        """SELECT * FROM rehearsal_days WHERE rehearsal_id = ? ORDER BY day""",
        (rehearsal_id,),
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["missing_columns"] = json.loads(item["missing_columns"])
        item["issues"] = json.loads(item["issues_json"])
        item.pop("issues_json", None)
        item["issues_truncated"] = bool(item["issues_truncated"])
        items.append(item)
    return items


def get_active_rehearsal(conn):
    row = conn.execute(
        "SELECT * FROM rehearsals WHERE enabled_at IS NOT NULL ORDER BY enabled_at DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def mark_rehearsal_enabled(conn, rehearsal_id, version):
    conn.execute(
        "UPDATE rehearsals SET enabled_at = ?, enabled_version = ? WHERE id = ?",
        (iso(utcnow()), version, rehearsal_id),
    )


def delete_rehearsal(conn, rehearsal_id):
    conn.execute("DELETE FROM rehearsal_days WHERE rehearsal_id = ?", (rehearsal_id,))
    conn.execute("DELETE FROM rehearsals WHERE id = ?", (rehearsal_id,))
