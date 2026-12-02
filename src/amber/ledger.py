"""F04 isolated staging ledger. No media access or production activation.

Caller must supply a controlled staging directory and quiesce legacy writers.
The SQLite read transaction gives a consistent source snapshot, not writer
exclusion. Source IDs must be stable across retries; no personal export.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import stat


class LedgerError(ValueError):
    """Unsupported, inconsistent or unavailable ledger state."""


SCHEMA_VERSION = 1
_APPLICATION_ID = 0x414D4252
# Exact audited column name, affinity, NOT NULL, default, PK ordinal.
_LEGACY = {
    "photo": {
        "processed": (("path", "TEXT", 0, None, 1), ("bytes", "INTEGER", 1, None, 0),
                      ("mtime_ns", "INTEGER", 1, None, 0), ("outcome", "TEXT", 1, None, 0),
                      ("updated", "TEXT", 0, "CURRENT_TIMESTAMP", 0)),
        "optimizer_migrations": (("name", "TEXT", 0, None, 1),),
    },
    "video": {"completed": (("path", "TEXT", 0, None, 1), ("size", "INTEGER", 0, None, 0),
                            ("mtime_ns", "INTEGER", 0, None, 0), ("saved", "INTEGER", 0, None, 0),
                            ("at", "INTEGER", 0, None, 0))},
    "watcher": {"seen": (("path", "TEXT", 0, None, 1), ("size", "INTEGER", 0, None, 0),
                         ("mtime_ns", "INTEGER", 0, None, 0), ("first_stable", "REAL", 0, None, 0),
                         ("attempted", "INTEGER", 0, "0", 0))},
}
_LEGACY_SQL = {
    "processed": "CREATE TABLE processed (path TEXT PRIMARY KEY, bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, outcome TEXT NOT NULL, updated TEXT DEFAULT CURRENT_TIMESTAMP)",
    "optimizer_migrations": "CREATE TABLE optimizer_migrations (name TEXT PRIMARY KEY)",
    "completed": "CREATE TABLE completed(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, saved INTEGER, at INTEGER)",
    "seen": "CREATE TABLE seen(path TEXT PRIMARY KEY,size INTEGER,mtime_ns INTEGER,first_stable REAL,attempted INTEGER DEFAULT 0)",
}
_DDL = (
    """CREATE TABLE migration_run (
        source_id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('photo','video','watcher')),
        device TEXT NOT NULL, inode TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
        migration_version INTEGER NOT NULL CHECK(migration_version=1), row_count INTEGER NOT NULL CHECK(row_count>=0),
        UNIQUE(device,inode))""",
    """CREATE TABLE legacy_observation (
        source_id TEXT NOT NULL REFERENCES migration_run(source_id), table_name TEXT NOT NULL,
        row_key TEXT NOT NULL, raw_json TEXT NOT NULL, disposition TEXT NOT NULL
            CHECK(disposition IN ('historical','quarantined')),
        reason TEXT, reported_saved_bytes INTEGER CHECK(reported_saved_bytes>=0),
        PRIMARY KEY(source_id,table_name,row_key),
        CHECK((disposition='historical' AND reason IS NULL) OR
              (disposition='quarantined' AND reason IS NOT NULL AND reported_saved_bytes IS NULL)))""",
)


@dataclass(frozen=True, slots=True)
class LegacySource:
    source_id: str
    kind: str
    path: object


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _raw(value):
    # Preserve nonstandard SQLite storage classes in quarantined rows losslessly.
    if isinstance(value, bytes):
        return {"sqlite_blob_hex": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        return {"sqlite_real": value.hex()}
    return value


def _identity(path):
    try:
        p = Path(path).absolute()
        st = p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_ino == 0:
            raise LedgerError("expected regular database file with identity")
        return p, (str(st.st_dev), str(st.st_ino))
    except (OSError, TypeError, ValueError) as exc:
        raise LedgerError("database identity unavailable") from exc


def _connect(path, mode, *, immutable=False):
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode + ("&immutable=1" if immutable else ""), uri=True, isolation_level=None, timeout=1)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        if mode == "ro":
            db.execute("PRAGMA query_only=ON")
        else:
            db.execute("PRAGMA synchronous=FULL")
        return db
    except BaseException:
        db.close()
        raise


def _schema(db):
    return tuple(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"))


def _check_integrity(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise LedgerError("database integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise LedgerError("database foreign key check failed")


def _check_target(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION or db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID:
        raise LedgerError("unknown ledger schema/application version")
    reference = sqlite3.connect(":memory:")
    try:
        for statement in _DDL:
            reference.execute(statement)
        if _schema(db) != _schema(reference):
            raise LedgerError("unexpected ledger schema")
    finally:
        reference.close()
    _check_integrity(db)
    # SQLite's physical integrity checks cannot detect a logically valid SQL
    # edit of a derived accounting field. Validate the complete bound snapshot
    # in the same transaction used by each caller to consume it.
    if not db.in_transaction:
        raise LedgerError("target validation requires a consistent transaction")
    seen_snapshots = set()
    for sid, kind, device, inode, digest, version, count in db.execute(
            "SELECT * FROM migration_run ORDER BY source_id"):
        if (not _text(sid) or kind not in _LEGACY or
                not _text(device) or not re.fullmatch(r"0|[1-9][0-9]*", device) or
                not _text(inode) or not re.fullmatch(r"[1-9][0-9]*", inode) or
                not _text(digest) or not re.fullmatch(r"[0-9a-f]{64}", digest) or
                version != SCHEMA_VERSION or not _int(count, 0)):
            raise LedgerError("invalid migration metadata")
        rows = db.execute("""SELECT table_name,row_key,raw_json,disposition,reason,reported_saved_bytes
            FROM legacy_observation WHERE source_id=? ORDER BY table_name,row_key""", (sid,)).fetchall()
        if len(rows) != count:
            raise LedgerError("ledger migration count mismatch")
        try:
            actual_digest = _snapshot_digest(kind, rows)
        except (TypeError, ValueError, OverflowError) as exc:
            raise LedgerError("invalid stored snapshot encoding") from exc
        if actual_digest != digest:
            raise LedgerError("ledger snapshot digest mismatch")
        for row in rows:
            _check_observation(kind, row)
        key = (kind, digest)
        if key in seen_snapshots:
            raise LedgerError("duplicate bound legacy snapshot")
        seen_snapshots.add(key)


@contextmanager
def _checked_read(db):
    """Validate and consume one SQLite read snapshot, not two autocommit reads."""
    if db.in_transaction:
        raise LedgerError("ledger already in transaction")
    try:
        db.execute("BEGIN")
        _check_target(db)
        yield
    except (sqlite3.Error, OSError) as exc:
        raise LedgerError("ledger read failed") from exc
    finally:
        if db.in_transaction:
            db.rollback()


def _check_legacy(db, kind):
    if db.execute("PRAGMA user_version").fetchone()[0] != 0 or db.execute("PRAGMA application_id").fetchone()[0] != 0:
        raise LedgerError("unknown legacy version/application")
    expected = _LEGACY[kind]
    actual = _schema(db)
    tables = {name for typ, name, _, _ in actual if typ == "table"}
    if tables != set(expected) or any(typ not in ("table", "index") or
            (typ == "index" and (sql is not None or not name.startswith("sqlite_autoindex_")))
            for typ, name, _, sql in actual):
        raise LedgerError("unexpected legacy schema objects")
    for table, columns in expected.items():
        sql = next(sql for typ, name, _, sql in actual if typ == "table" and name == table)
        if re.sub(r"\s+", "", sql).lower() != re.sub(r"\s+", "", _LEGACY_SQL[table]).lower():
            raise LedgerError("unexpected legacy table definition")
        # All SQL identifiers come from the fixed audited schema, never inputs.
        found = tuple((name, typ.upper(), nn, default, pk) for _, name, typ, nn, default, pk, hidden
                      in db.execute(f'PRAGMA table_xinfo("{table}")') if not hidden)
        if found != columns or len(db.execute(f'PRAGMA table_xinfo("{table}")').fetchall()) != len(columns):
            raise LedgerError("unexpected legacy columns")
        indexes = db.execute(f'PRAGMA index_list("{table}")').fetchall()
        if len(indexes) != 1 or indexes[0][3] != "pk" or indexes[0][4] != 0:
            raise LedgerError("unexpected legacy key structure")
    _check_integrity(db)


def _text(value):
    return type(value) is str and bool(value) and "\x00" not in value


def _int(value, minimum=None):
    return type(value) is int and (minimum is None or value >= minimum)


def _classify(table, row):
    if table == "optimizer_migrations":
        valid = _text(row[0])
    elif table == "processed":
        path, size, mtime, outcome, updated = row
        valid = _text(path) and _int(size, 0) and _int(mtime) and _text(outcome) and (updated is None or _text(updated))
    elif table == "completed":
        path, size, mtime, saved, at = row
        valid = _text(path) and _int(size, 0) and _int(mtime) and _int(saved, 0) and _int(at)
    else:
        path, size, mtime, first, attempted = row
        valid = (_text(path) and _int(size, 0) and _int(mtime) and type(first) in (int, float)
                 and math.isfinite(first) and first >= 0 and _int(attempted, 0) and attempted <= 1)
    return ("historical", None, row[3] if table == "completed" else None) if valid else ("quarantined", "invalid_legacy_values", None)


def _snapshot_digest(kind, observations):
    # Keep the v1 digest format unchanged: rows include raw AND derived fields.
    return hashlib.sha256(_json([kind, _LEGACY[kind], observations]).encode()).hexdigest()


def _decode_raw(value):
    """Reverse only the tagged SQLite storage classes emitted by _raw."""
    if type(value) is dict:
        if set(value) == {"sqlite_blob_hex"} and type(value["sqlite_blob_hex"]) is str:
            return bytes.fromhex(value["sqlite_blob_hex"])
        if set(value) == {"sqlite_real"} and type(value["sqlite_real"]) is str:
            number = float.fromhex(value["sqlite_real"])
            if not math.isfinite(number):
                return number
        raise ValueError("invalid tagged SQLite value")
    if value is None or type(value) in (str, int, float):
        return value
    raise ValueError("invalid SQLite value")


def _check_observation(kind, row):
    """Reject inconsistent raw/derived fields even if a digest was recomputed."""
    table, key, raw, disposition, reason, saved = row
    try:
        columns = _LEGACY[kind][table]
        names = [c[0] for c in columns]
        record = json.loads(raw)
        if type(record) is not dict or set(record) != set(names):
            raise ValueError("invalid observation fields")
        values = [_decode_raw(record[name]) for name in names]
        if _json(dict(zip(names, map(_raw, values)))) != raw:
            raise ValueError("noncanonical observation")
        if values[0] is not None:
            expected_key = _json(["pk", _raw(values[0])])
        else:
            parsed = json.loads(key)
            if (type(parsed) is not list or len(parsed) != 2 or
                    parsed[0] != "null_rowid" or not _int(parsed[1])):
                raise ValueError("invalid null primary key")
            expected_key = _json(parsed)
        if key != expected_key or (disposition, reason, saved) != _classify(table, values):
            raise ValueError("inconsistent derived observation")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise LedgerError("invalid stored legacy observation") from exc


def _snapshot(source, target_identity):
    if type(source) is not LegacySource or not _text(source.source_id) or type(source.kind) is not str or source.kind not in _LEGACY:
        raise LedgerError("invalid legacy source descriptor")
    path, identity = _identity(source.path)
    if identity == target_identity:
        raise LedgerError("source aliases target ledger")
    # Read-only SQLite may create WAL coordination sidecars on a writable directory.
    # For a quiesced, checkpointed WAL DB with neither sidecar, immutable read
    # avoids creating sidecars. Never use immutable=1 when a WAL exists.
    with path.open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\x00":
        raise LedgerError("not a SQLite database")
    sidecars = tuple(Path(str(path) + suffix) for suffix in ("-wal", "-shm"))
    present = tuple(os.path.lexists(p) for p in sidecars)
    wal_mode = header[18:20] == b"\x02\x02"
    if wal_mode and any(present) and not all(p.is_file() and not p.is_symlink() for p in sidecars):
        raise LedgerError("WAL input requires both regular WAL/SHM sidecars or neither")
    immutable = wal_mode and not any(present)
    if os.path.lexists(str(path) + "-journal"):
        raise LedgerError("rollback journal present; quiesce and recover source first")
    db = _connect(path, "ro", immutable=immutable)
    try:
        db.execute("BEGIN")
        _check_legacy(db, source.kind)
        observations = []
        for table, columns in sorted(_LEGACY[source.kind].items()):
            names = [c[0] for c in columns]
            for rid, *values in db.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid'):
                # Non-null primary key is the stable key; NULL keys use rowid for quarantine.
                key = _json(["pk", _raw(values[0])] if values[0] is not None else ["null_rowid", rid])
                raw = _json(dict(zip(names, map(_raw, values))))
                disposition, reason, saved = _classify(table, values)
                observations.append((table, key, raw, disposition, reason, saved))
        observations.sort(key=lambda row: (row[0], row[1]))
        digest = _snapshot_digest(source.kind, observations)
        if immutable and any(os.path.lexists(p) for p in sidecars):
            raise LedgerError("WAL sidecar appeared during quiesced read")
        if _identity(path)[1] != identity:
            raise LedgerError("legacy database identity changed")
        return (source.source_id, source.kind, *identity, digest, SCHEMA_VERSION, len(observations)), observations
    finally:
        db.close()


class Ledger:
    """Explicit staging ledger; use context manager. No native commit API yet."""
    def __init__(self, path, db, identity):
        self._path, self._db, self._identity = path, db, identity

    @classmethod
    def create(cls, path):
        p = Path(path).absolute()
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            raise LedgerError("cannot exclusively create staging ledger") from exc
        os.close(fd)
        db = None
        try:
            _, identity = _identity(p)
            db = _connect(p, "rw")
            db.execute("BEGIN IMMEDIATE")
            for sql in _DDL:
                db.execute(sql)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            db.commit()
            with _checked_read(db):
                pass
            return cls(p, db, identity)
        except (sqlite3.Error, OSError, LedgerError) as exc:
            if db is not None:
                db.close()
            # Keep failed staging artifact for explicit operator inspection, never overwrite.
            raise LedgerError("staging ledger initialization failed") from exc

    @classmethod
    def open(cls, path):
        p, identity = _identity(path)
        db = None
        try:
            db = _connect(p, "rw")
            with _checked_read(db):
                pass
            return cls(p, db, identity)
        except (sqlite3.Error, OSError, LedgerError) as exc:
            if db is not None:
                db.close()
            raise LedgerError("cannot open validated ledger") from exc

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check_identity(self):
        if _identity(self._path)[1] != self._identity:
            raise LedgerError("staging ledger identity changed")

    def summary(self):
        self._check_identity()
        with _checked_read(self._db):
            rows = self._db.execute("SELECT disposition,reported_saved_bytes FROM legacy_observation").fetchall()
            result = {"sources": self._db.execute("SELECT count(*) FROM migration_run").fetchone()[0],
                      "legacy_rows": len(rows), "quarantined": sum(d == "quarantined" for d, _ in rows),
                      "legacy_reported_saved_bytes": sum(v for _, v in rows if v is not None),
                      "native_committed_count": 0, "native_committed_saved_bytes": 0}
            self._check_identity()
            return result

    def legacy_rows(self):
        """Detached local-only dict copies, including raw values; never export."""
        self._check_identity()
        with _checked_read(self._db):
            cur = self._db.execute("SELECT * FROM legacy_observation ORDER BY source_id,table_name,row_key")
            rows = tuple(dict(zip((d[0] for d in cur.description), row)) for row in cur)
            self._check_identity()
            return rows

    def import_legacy(self, sources, *, dry_run=False, fault=None):
        """Atomic batch import to this staging DB; dry-run performs no target writes.

        Fault hook is for synthetic tests only; stages after_snapshot, after_row,
        before_commit. A failed batch has no migration rows or savings events.
        """
        if type(dry_run) is not bool or (fault is not None and not callable(fault)):
            raise LedgerError("invalid migration options")
        hook = fault if fault is not None else lambda stage: None
        if self._db.in_transaction:
            raise LedgerError("ledger already in transaction")
        if _identity(self._path)[1] != self._identity:
            raise LedgerError("staging ledger identity changed")
        try:
            snapshots = [_snapshot(s, self._identity) for s in sources]
            if len({s[0][0] for s in snapshots}) != len(snapshots) or len({s[0][2:4] for s in snapshots}) != len(snapshots):
                raise LedgerError("duplicate source ID or physical database")
            hook("after_snapshot")
            if _identity(self._path)[1] != self._identity:
                raise LedgerError("staging ledger identity changed")
            self._db.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            _check_target(self._db)
            result = dict(imported=0, already_present=0, quarantined=0, legacy_reported_saved_bytes=0)
            seen_snapshots = set(self._db.execute("SELECT kind,snapshot_sha256 FROM migration_run"))
            for meta, rows in snapshots:
                sid = meta[0]
                existing = self._db.execute("SELECT * FROM migration_run WHERE source_id=?", (sid,)).fetchone()
                if existing is not None:
                    if existing != meta:
                        raise LedgerError("legacy source changed; explicit reconciliation required")
                    stored = self._db.execute("SELECT table_name,row_key,raw_json,disposition,reason,reported_saved_bytes FROM legacy_observation WHERE source_id=? ORDER BY table_name,row_key", (sid,)).fetchall()
                    if stored != rows:
                        raise LedgerError("stored legacy observations differ from snapshot")
                    result["already_present"] += len(rows)
                    continue
                if self._db.execute("SELECT 1 FROM migration_run WHERE device=? AND inode=?", meta[2:4]).fetchone():
                    raise LedgerError("physical legacy database already imported under another ID")
                snapshot_key = (meta[1], meta[4])
                if snapshot_key in seen_snapshots:
                    raise LedgerError("identical legacy snapshot under another source ID; reconcile explicitly")
                seen_snapshots.add(snapshot_key)
                if not dry_run:
                    self._db.execute("INSERT INTO migration_run VALUES (?,?,?,?,?,?,?)", meta)
                for row in rows:
                    if not dry_run:
                        self._db.execute("INSERT INTO legacy_observation VALUES (?,?,?,?,?,?,?)", (sid, *row))
                        hook("after_row")
                    result["imported"] += 1
                    result["quarantined"] += row[3] == "quarantined"
                    result["legacy_reported_saved_bytes"] += row[5] if row[5] is not None else 0
            if not dry_run:
                hook("before_commit")
                _check_target(self._db)
                self._db.commit()
            else:
                self._db.rollback()
            return result
        except BaseException as exc:
            if self._db.in_transaction:
                self._db.rollback()
            if isinstance(exc, (sqlite3.Error, OSError)):
                raise LedgerError("legacy migration failed") from exc
            raise
