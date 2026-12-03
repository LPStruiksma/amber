from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import shutil
import tempfile
import unittest
from amber.ledger import Ledger, LedgerError, LegacySource

PHOTO = """CREATE TABLE processed(path TEXT PRIMARY KEY, bytes INTEGER NOT NULL,
mtime_ns INTEGER NOT NULL, outcome TEXT NOT NULL, updated TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE optimizer_migrations(name TEXT PRIMARY KEY);"""
VIDEO = "CREATE TABLE completed(path TEXT PRIMARY KEY,size INTEGER,mtime_ns INTEGER,saved INTEGER,at INTEGER)"
WATCH = "CREATE TABLE seen(path TEXT PRIMARY KEY,size INTEGER,mtime_ns INTEGER,first_stable REAL,attempted INTEGER DEFAULT 0)"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / "stage.db"

    def source(self, kind, schema, inserts=()):
        path = self.root / (kind + ".db")
        db = sqlite3.connect(path)
        try:
            db.executescript(schema)
            for sql, args in inserts:
                db.execute(sql, args)
            db.commit()
        finally:
            db.close()
        return LegacySource(kind, kind, path)

    def fixtures(self):
        return [self.source("photo", PHOTO, [
            ("INSERT INTO processed VALUES(?,?,?,?,?)", ("/synthetic/a.jpg", 12, 3, "compressed-jpeg", None)),
            ("INSERT INTO processed VALUES(?,?,?,?,?)", ("/synthetic/b.jpg", 20, 4, "skip:timeout", "2020-01-01")),
            ("INSERT INTO optimizer_migrations VALUES(?)", ("v7-app14-padding",))]),
            self.source("video", VIDEO, [("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/c.mp4", 100, 8, 50, 1))]),
            self.source("watcher", WATCH, [("INSERT INTO seen VALUES(?,?,?,?,?)", ("/synthetic/d.jpg", 12, 3, 1.5, 1))])]

    def test_import_history_and_replay(self):
        sources = self.fixtures()
        before = [digest(s.path) for s in sources]
        with Ledger.create(self.target) as ledger:
            self.assertEqual(ledger.import_legacy(sources), dict(imported=5, already_present=0, quarantined=0, legacy_reported_saved_bytes=50))
            summary = ledger.summary()
            self.assertEqual(summary, dict(sources=3, legacy_rows=5, quarantined=0, legacy_reported_saved_bytes=50, native_committed_count=0, native_committed_saved_bytes=0))
            self.assertEqual(ledger.import_legacy(sources)["already_present"], 5)
            self.assertEqual(ledger.summary(), summary)
            rows = ledger.legacy_rows()
            self.assertIn("skip:timeout", [json.loads(r["raw_json"]).get("outcome") for r in rows])
            rows[0]["raw_json"] = "tampered"
            self.assertNotEqual(ledger.legacy_rows()[0]["raw_json"], "tampered")
        with Ledger.open(self.target) as ledger:
            self.assertEqual(ledger.summary(), summary)
        self.assertEqual([digest(s.path) for s in sources], before)

    def test_dry_run_and_atomic_interruption(self):
        sources = self.fixtures()
        with Ledger.create(self.target) as ledger:
            before = digest(self.target)
            self.assertEqual(ledger.import_legacy(sources, dry_run=True)["imported"], 5)
            self.assertEqual(digest(self.target), before)
            self.assertEqual(ledger.summary()["legacy_rows"], 0)
            for boundary in ("after_snapshot", "after_row", "before_commit"):
                def fault(stage):
                    if stage == boundary:
                        raise RuntimeError("injected")
                with self.subTest(boundary=boundary), self.assertRaises(RuntimeError):
                    ledger.import_legacy(sources, fault=fault)
                self.assertEqual(ledger.summary()["sources"], 0)
            self.assertEqual(ledger.import_legacy(sources)["imported"], 5)

    def test_changed_source_and_alias_rejected(self):
        source = self.fixtures()[1]
        with Ledger.create(self.target) as ledger:
            ledger.import_legacy([source])
            with self.assertRaises(LedgerError):
                ledger.import_legacy([LegacySource("new-id", "video", source.path)])
            with closing(sqlite3.connect(source.path)) as db, db:
                db.execute("UPDATE completed SET saved=60")
            with self.assertRaises(LedgerError):
                ledger.import_legacy([source])
            self.assertEqual(ledger.summary()["legacy_reported_saved_bytes"], 50)
            with self.assertRaises(LedgerError):
                ledger.import_legacy([LegacySource("target", "video", self.target)])

    def test_copied_snapshot_is_not_double_counted(self):
        source = self.fixtures()[1]
        copied = self.root / "copy.db"
        shutil.copyfile(source.path, copied)
        duplicate = LegacySource("copy", "video", copied)
        with Ledger.create(self.target) as ledger:
            with self.assertRaises(LedgerError):
                ledger.import_legacy([source, duplicate], dry_run=True)
            with self.assertRaises(LedgerError):
                ledger.import_legacy([source, duplicate])
            self.assertEqual(ledger.summary()["legacy_rows"], 0)
            ledger.import_legacy([source])
            with self.assertRaises(LedgerError):
                ledger.import_legacy([duplicate])
            self.assertEqual(ledger.summary()["legacy_reported_saved_bytes"], 50)

    def test_unknown_schema_and_version_fail_closed(self):
        valid = self.source("video", VIDEO)
        invalid = self.source("watcher", "CREATE TABLE seen(path TEXT PRIMARY KEY)")
        with Ledger.create(self.target) as ledger:
            with self.assertRaises(LedgerError):
                ledger.import_legacy([valid, invalid])
            self.assertEqual(ledger.summary()["sources"], 0)
            with closing(sqlite3.connect(valid.path)) as db, db:
                db.execute("PRAGMA user_version=9")
            with self.assertRaises(LedgerError):
                ledger.import_legacy([valid])
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("PRAGMA user_version=2")
        before = digest(self.target)
        with self.assertRaises(LedgerError):
            Ledger.open(self.target)
        self.assertEqual(digest(self.target), before)
        with self.assertRaises(LedgerError):
            Ledger.create(self.target)
        self.assertEqual(digest(self.target), before)

    def test_quarantine_and_nullable_values(self):
        s = self.source("video", VIDEO, [
            ("INSERT INTO completed VALUES(?,?,?,?,?)", (None, 5, None, 4, 1)),
            ("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/x", -1, 0, 100, 1)),
            ("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/y", 1, 0, 10, 1)),
            ("INSERT INTO completed VALUES(?,?,?,?,?)", (b"bad", 1, 0, 99, 1))])
        with Ledger.create(self.target) as ledger:
            result = ledger.import_legacy([s])
            self.assertEqual((result["imported"], result["quarantined"], result["legacy_reported_saved_bytes"]), (4, 3, 10))
            self.assertEqual(ledger.summary()["native_committed_count"], 0)
            self.assertIn({"sqlite_blob_hex": "626164"}, [json.loads(r["raw_json"])["path"] for r in ledger.legacy_rows()])

    def test_wal_snapshot_with_uncheckpointed_rows_and_closed_wal(self):
        s = self.source("photo", PHOTO)
        db = sqlite3.connect(s.path)
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("INSERT INTO processed VALUES(?,?,?,?,?)", ("/synthetic/wal", 1, 1, "skip", None))
            db.commit()
            wal = Path(str(s.path) + "-wal")
            before = digest(s.path), digest(wal)
            with Ledger.create(self.target) as ledger:
                self.assertEqual(ledger.import_legacy([s])["imported"], 1)
                self.assertEqual((digest(s.path), digest(wal)), before)
        finally:
            db.close()
        self.assertFalse(wal.exists())
        with Ledger.open(self.target) as ledger:
            self.assertEqual(ledger.import_legacy([s])["already_present"], 1)
        self.assertFalse(wal.exists())
        self.assertFalse(Path(str(s.path) + "-shm").exists())

    def test_logical_corruption_rejected_on_open_and_reads(self):
        s = self.source("video", VIDEO, [
            ("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/a", 100, 8, 50, 1))])
        mutations = (
            "UPDATE legacy_observation SET reported_saved_bytes=reported_saved_bytes+100",
            "UPDATE legacy_observation SET raw_json='{}'",
            "UPDATE legacy_observation SET raw_json=x'00'",
            "UPDATE legacy_observation SET row_key='[]'",
            "UPDATE migration_run SET snapshot_sha256=printf('%064d',0)",
        )
        for i, sql in enumerate(mutations):
            path = self.root / ("corrupt-" + str(i) + ".db")
            with self.subTest(sql=sql), Ledger.create(path) as ledger:
                ledger.import_legacy([s])
                db = sqlite3.connect(path)
                try:
                    db.execute(sql)
                    db.commit()
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                finally:
                    db.close()
                before = digest(path)
                for read in (ledger.summary, ledger.legacy_rows,
                             lambda: ledger.import_legacy([s], dry_run=True),
                             lambda: ledger.import_legacy([s])):
                    with self.assertRaises(LedgerError):
                        read()
                with self.assertRaises(LedgerError):
                    Ledger.open(path)
                self.assertEqual(digest(path), before)

    def test_recomputed_digest_does_not_authorize_false_derived_savings(self):
        from amber.ledger import _snapshot_digest
        s = self.source("video", VIDEO, [
            ("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/a", 100, 8, 50, 1))])
        with Ledger.create(self.target) as ledger:
            ledger.import_legacy([s])
        db = sqlite3.connect(self.target)
        try:
            db.execute("UPDATE legacy_observation SET reported_saved_bytes=999")
            rows = db.execute("""SELECT table_name,row_key,raw_json,disposition,reason,reported_saved_bytes
                FROM legacy_observation ORDER BY table_name,row_key""").fetchall()
            db.execute("UPDATE migration_run SET snapshot_sha256=?", (_snapshot_digest("video", rows),))
            db.commit()
        finally:
            db.close()
        with self.assertRaises(LedgerError):
            Ledger.open(self.target)

    def test_duplicate_batch_and_corrupt_target(self):
        s = self.source("video", VIDEO)
        with Ledger.create(self.target) as ledger:
            with self.assertRaises(LedgerError):
                ledger.import_legacy([s, s])
            self.assertEqual(ledger.summary()["sources"], 0)
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("CREATE TABLE foreign_table(x)")
        with self.assertRaises(LedgerError):
            Ledger.open(self.target)


if __name__ == "__main__":
    unittest.main()
