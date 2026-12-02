"""F11b-b independent synthetic migration tests; no personal DB or media.
Run fixture oracle alone: python test_ledger_acceptance.py FixtureOracle -v
Run full suite with pinned CORE: PYTHONPATH=src python -m unittest discover
    -s tests -p test_ledger_acceptance.py -v (as one command).
Missing CORE import is a blocked gate, never a skip.
"""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

# DDL independently transcribed from the hash-verified supplied V7 archive.
DDL = {
    "photo": (
        "CREATE TABLE processed (path TEXT PRIMARY KEY, bytes INTEGER NOT NULL, "
        "mtime_ns INTEGER NOT NULL, outcome TEXT NOT NULL, updated TEXT DEFAULT CURRENT_TIMESTAMP)",
        "CREATE TABLE optimizer_migrations (name TEXT PRIMARY KEY)",
    ),
    "video": ("CREATE TABLE completed(path TEXT PRIMARY KEY, size INTEGER, "
              "mtime_ns INTEGER, saved INTEGER, at INTEGER)",),
    "watcher": ("CREATE TABLE seen(path TEXT PRIMARY KEY,size INTEGER,mtime_ns INTEGER,"
                "first_stable REAL,attempted INTEGER DEFAULT 0)",),
}
ROWS = {
    "processed": (
        ("/synthetic/shared.jpg", 8_000_000, 1700000000000000001, "compressed-jpeg", "2025-01-02 03:04:05"),
        ("/synthetic/protected.jpg", 9_000_000, 1700000000000000002, "skip:special-APP14", None),
        ("/synthetic/retry.png", 7_000_000, 1700000000000000003, "skip:png-timeout", "2025-01-03 04:05:06"),
        ("/synthetic/changed.jpg", 9_000_000, 1700000000000000004, "skip:source-changed-during-encoding", "2025-01-04 05:06:07"),
    ),
    "optimizer_migrations": (("v7-app14-padding",),),
    "completed": (
        ("/synthetic/movie.mp4", 24_000_000, 1700000000000000005, 1_000_000, 1700000000),
        ("/synthetic/other.mp4", 21_000_000, 1700000000000000006, 600_000, 1700000001),
    ),
    "seen": (
        ("/synthetic/shared.jpg", 8_000_000, 1700000000000000001, 1700000000.25, 1),
        ("/synthetic/unattempted.jpg", 9_000_000, 1700000000000000007, 1700000001.5, 0),
        ("/synthetic/movie.mp4", 24_000_000, 1700000000000000005, 1700000002.75, 1),
    ),
}
TABLES = {"photo": ("processed", "optimizer_migrations"),
          "video": ("completed",), "watcher": ("seen",)}


def make_legacy(path, kind, empty=False):
    # No invocation of legacy optimizers: their initialization can mutate history.
    with sqlite3.connect(path) as db:
        for statement in DDL[kind]:
            db.execute(statement)
        if not empty:
            for table in TABLES[kind]:
                rows = ROWS[table]
                db.executemany("INSERT INTO " + table + " VALUES (" +
                               ",".join("?" for _ in rows[0]) + ")", rows)
    db.close()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class FixtureOracle(unittest.TestCase):
    def test_exact_schema_rows_and_units(self):
        with tempfile.TemporaryDirectory() as d:
            for kind, tables in TABLES.items():
                path = Path(d) / (kind + ".sqlite")
                make_legacy(path, kind)
                with sqlite3.connect(path) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    for table in tables:
                        self.assertCountEqual(db.execute("SELECT * FROM " + table).fetchall(), ROWS[table])
                db.close()
            self.assertEqual(sum(r[3] for r in ROWS["completed"]), 1_600_000)
            self.assertIsNone(ROWS["processed"][1][4])
            self.assertEqual(ROWS["processed"][0][0], ROWS["seen"][0][0])

    def test_empty_legacy_schemas(self):
        with tempfile.TemporaryDirectory() as d:
            for kind, tables in TABLES.items():
                path = Path(d) / (kind + ".sqlite")
                make_legacy(path, kind, empty=True)
                with sqlite3.connect(path) as db:
                    for table in tables:
                        self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone(), (0,))
                db.close()


class InjectedFailure(RuntimeError):
    pass


class LedgerAcceptance(unittest.TestCase):
    def setUp(self):
        from amber.ledger import Ledger, LedgerError, LegacySource
        self.Ledger, self.Error, self.Source = Ledger, LedgerError, LegacySource
        temp = tempfile.TemporaryDirectory(prefix="amber-qa-ledger-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paths = {kind: self.root / (kind + ".sqlite") for kind in TABLES}
        for kind, path in self.paths.items():
            make_legacy(path, kind)
        self.sources = [self.Source(kind, kind, path) for kind, path in self.paths.items()]
        self.originals = self.source_hashes()
        self.target = self.root / "target.sqlite"

    def source_hashes(self):
        return {kind: digest(path) for kind, path in self.paths.items()}

    def snapshot(self, ledger):
        return (ledger.summary(), ledger.legacy_rows())

    def test_dry_run_and_replay(self):
        with self.Ledger.create(self.target) as ledger:
            before = self.snapshot(ledger)
            plan = ledger.import_legacy(self.sources, dry_run=True)
            self.assertEqual(self.snapshot(ledger), before)
            self.assertEqual(self.source_hashes(), self.originals)
            result = ledger.import_legacy(self.sources)
            self.assertEqual(result["legacy_reported_saved_bytes"], 1_600_000)
            self.assertEqual(plan["imported"], result["imported"])
            self.assertGreater(result["imported"], 0)
            committed = self.snapshot(ledger)
            replay = ledger.import_legacy(self.sources)
            self.assertEqual(replay["imported"], 0)
            self.assertEqual(self.snapshot(ledger), committed)
        with self.Ledger.open(self.target) as ledger:
            self.assertEqual(self.snapshot(ledger), committed)
            ledger.import_legacy(self.sources)
            self.assertEqual(self.snapshot(ledger), committed)
        self.assertEqual(self.source_hashes(), self.originals)

    def test_unknown_legacy_schema_rolls_back_batch(self):
        with sqlite3.connect(self.paths["watcher"]) as db:
            db.execute("ALTER TABLE seen ADD COLUMN unexpected TEXT")
        db.close()
        originals = self.source_hashes()
        with self.Ledger.create(self.target) as ledger:
            before = self.snapshot(ledger)
            with self.assertRaises(self.Error):
                ledger.import_legacy(self.sources)
            self.assertEqual(self.snapshot(ledger), before)
        self.assertEqual(self.source_hashes(), originals)

    def test_unknown_target_version_and_existing_target(self):
        with self.Ledger.create(self.target):
            pass
        original = digest(self.target)
        with self.assertRaises(self.Error):
            self.Ledger.create(self.target)
        self.assertEqual(digest(self.target), original)
        with sqlite3.connect(self.target) as db:
            db.execute("PRAGMA user_version=9999")
        db.close()
        original = digest(self.target)
        with self.assertRaises(self.Error):
            self.Ledger.open(self.target)
        self.assertEqual(digest(self.target), original)

    def test_corrupt_source_rejected_without_partial_import(self):
        self.paths["video"].write_bytes(b"not a SQLite database")
        originals = self.source_hashes()
        with self.Ledger.create(self.target) as ledger:
            before = self.snapshot(ledger)
            with self.assertRaises(self.Error):
                ledger.import_legacy(self.sources)
            self.assertEqual(self.snapshot(ledger), before)
        self.assertEqual(self.source_hashes(), originals)

    def test_fault_boundaries_rollback_and_retry(self):
        for stage in ("after_snapshot", "after_row", "before_commit"):
            with self.subTest(stage=stage):
                target = self.root / (stage + ".sqlite")
                hit = []
                def fault(actual):
                    if actual == stage:
                        hit.append(actual)
                        raise InjectedFailure(stage)
                with self.Ledger.create(target) as ledger:
                    before = self.snapshot(ledger)
                    with self.assertRaises((InjectedFailure, self.Error)):
                        ledger.import_legacy(self.sources, fault=fault)
                    self.assertTrue(hit, "required hook did not execute")
                    self.assertEqual(self.snapshot(ledger), before)
                with self.Ledger.open(target) as ledger:
                    self.assertEqual(self.snapshot(ledger), before)
                    self.assertGreater(ledger.import_legacy(self.sources)["imported"], 0)
                    after = self.snapshot(ledger)
                    ledger.import_legacy(self.sources)
                    self.assertEqual(self.snapshot(ledger), after)
                self.assertEqual(self.source_hashes(), self.originals)

    def test_hard_exit_before_commit(self):
        with self.Ledger.create(self.target) as ledger:
            before = self.snapshot(ledger)
        code = """
import os, sys
from pathlib import Path
from amber.ledger import Ledger, LegacySource
with Ledger.open(Path(sys.argv[1])) as ledger:
    def fault(stage):
        if stage == 'before_commit':
            os._exit(73)
    ledger.import_legacy([LegacySource('photo', 'photo', Path(sys.argv[2]))], fault=fault)
"""
        run = subprocess.run([sys.executable, "-c", code, str(self.target),
                              str(self.paths["photo"])], timeout=30, check=False)
        self.assertEqual(run.returncode, 73, "hard-exit hook not reached")
        with self.Ledger.open(self.target) as ledger:
            self.assertEqual(self.snapshot(ledger), before)
            self.assertGreater(ledger.import_legacy(self.sources)["imported"], 0)
        self.assertEqual(self.source_hashes(), self.originals)

    def test_changed_source_same_id_is_not_silently_reimported(self):
        with self.Ledger.create(self.target) as ledger:
            ledger.import_legacy(self.sources)
            before = self.snapshot(ledger)
            with sqlite3.connect(self.paths["video"]) as db:
                db.execute("UPDATE completed SET saved=saved+1")
            db.close()
            originals = self.source_hashes()
            with self.assertRaises(self.Error):
                ledger.import_legacy(self.sources)
            self.assertEqual(self.snapshot(ledger), before)
            self.assertEqual(self.source_hashes(), originals)


    def test_exact_imported_rows_and_accounting(self):
        import json
        expected = []
        for kind, tables in TABLES.items():
            with sqlite3.connect(self.paths[kind]) as db:
                for table in tables:
                    cursor = db.execute("SELECT * FROM " + table)
                    names = [col[0] for col in cursor.description]
                    for row in cursor:
                        expected.append((kind, table, dict(zip(names, row)),
                                         row[3] if table == "completed" else None))
            db.close()
        with self.Ledger.create(self.target) as ledger:
            before = digest(self.target)
            self.assertEqual(ledger.import_legacy(self.sources, dry_run=True),
                             dict(imported=10, already_present=0, quarantined=0,
                                  legacy_reported_saved_bytes=1_600_000))
            self.assertEqual(digest(self.target), before)
            ledger.import_legacy(self.sources)
            rows = ledger.legacy_rows()
            self.assertCountEqual([(r["source_id"], r["table_name"],
                                    json.loads(r["raw_json"]), r["reported_saved_bytes"])
                                   for r in rows], expected)
            self.assertTrue(all(r["disposition"] == "historical" and r["reason"] is None
                                for r in rows))
            self.assertEqual(ledger.summary(), dict(sources=3, legacy_rows=10,
                quarantined=0, legacy_reported_saved_bytes=1_600_000,
                native_committed_count=0, native_committed_saved_bytes=0))
            self.assertEqual(ledger.import_legacy(self.sources),
                             dict(imported=0, already_present=10, quarantined=0,
                                  legacy_reported_saved_bytes=0))
            rows[0]["raw_json"] = "mutated detached result"
            self.assertNotEqual(ledger.legacy_rows()[0]["raw_json"], rows[0]["raw_json"])
        self.assertEqual(self.source_hashes(), self.originals)
        with sqlite3.connect(self.target) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        db.close()

    def test_empty_sources_import_and_replay(self):
        sources = []
        for kind in TABLES:
            path = self.root / ("empty-" + kind + ".sqlite")
            make_legacy(path, kind, empty=True)
            sources.append(self.Source(kind, kind, path))
        originals = [digest(s.path) for s in sources]
        with self.Ledger.create(self.target) as ledger:
            self.assertEqual(ledger.import_legacy(sources)["imported"], 0)
            self.assertEqual(ledger.summary()["sources"], 3)
            before = self.snapshot(ledger)
            ledger.import_legacy(sources)
            self.assertEqual(self.snapshot(ledger), before)
        self.assertEqual([digest(s.path) for s in sources], originals)

    def test_quarantine_retains_raw_values_without_savings(self):
        import json
        with sqlite3.connect(self.paths["video"]) as db:
            db.executemany("INSERT INTO completed VALUES(?,?,?,?,?)", [
                (None, 42, None, 500, 7), (None, 43, None, 600, 8),
                ("/synthetic/negative", -1, 0, 900, 9),
                (b"\xff", 1, 0, 999, 10)])
        db.close()
        originals = self.source_hashes()
        with self.Ledger.create(self.target) as ledger:
            result = ledger.import_legacy(self.sources)
            self.assertEqual(result, dict(imported=14, already_present=0, quarantined=4,
                                         legacy_reported_saved_bytes=1_600_000))
            rows = [r for r in ledger.legacy_rows() if r["disposition"] == "quarantined"]
            self.assertEqual(len({r["row_key"] for r in rows}), 4)
            self.assertTrue(all(r["reported_saved_bytes"] is None and r["reason"] for r in rows))
            self.assertCountEqual([json.loads(r["raw_json"])["path"] for r in rows],
                                  [None, None, "/synthetic/negative", {"sqlite_blob_hex": "ff"}])
            self.assertEqual(ledger.summary()["native_committed_saved_bytes"], 0)
        self.assertEqual(self.source_hashes(), originals)

    def test_wal_snapshot_excludes_uncommitted_rows(self):
        import json
        path = self.paths["video"]
        writer = sqlite3.connect(path)
        try:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/committed", 100, 1, 5, 1))
            writer.commit()
            writer.execute("INSERT INTO completed VALUES(?,?,?,?,?)", ("/synthetic/uncommitted", 100, 1, 99, 1))
            wal = Path(str(path) + "-wal")
            before = digest(path), digest(wal)
            with self.Ledger.create(self.target) as ledger:
                result = ledger.import_legacy(self.sources)
                self.assertEqual(result["legacy_reported_saved_bytes"], 1_600_005)
                paths = [json.loads(r["raw_json"]).get("path") for r in ledger.legacy_rows()]
                self.assertIn("/synthetic/committed", paths)
                self.assertNotIn("/synthetic/uncommitted", paths)
                self.assertEqual((digest(path), digest(wal)), before)
            writer.rollback()
        finally:
            writer.close()

    def test_logical_target_corruption_rejected_on_open(self):
        with self.Ledger.create(self.target) as ledger:
            ledger.import_legacy(self.sources)
        # Valid SQL and constraints, but contradicts the retained raw source row
        # and bound snapshot digest. Do not silently report inflated history.
        with sqlite3.connect(self.target) as db:
            db.execute("UPDATE legacy_observation SET reported_saved_bytes=reported_saved_bytes+100 "
                       "WHERE table_name='completed'")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        db.close()
        original = digest(self.target)
        try:
            with self.assertRaises(self.Error):
                with self.Ledger.open(self.target):
                    pass
        finally:
            self.assertEqual(digest(self.target), original)


if __name__ == "__main__":
    unittest.main()
