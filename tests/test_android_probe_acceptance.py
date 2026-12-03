"""Independent R0 safety checks, synthetic fixtures only; not Android proof."""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import android_probe as probe


class ProbeAcceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="amber-qa-r0-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "scratch-private-sentinel"
        self.root.mkdir()
        self.outside = self.base / "outside-private-sentinel.bin"
        self.outside.write_bytes(b"outside original")
        self.sentinel = self.root / "existing-private-sentinel.bin"
        self.sentinel.write_bytes(b"existing original")

    def assert_report(self, report, status, cleanup):
        self.assertEqual(report["status"], status)
        self.assertEqual(report["cleanup"], cleanup)
        self.assertIs(report["replacement_authorized"], False)
        self.assertEqual(set(report), {"schema_version", "status", "cleanup", "filesystem",
                                      "free_bytes", "jpegtran_available", "replacement_authorized", "checks"})
        self.assertEqual(report["schema_version"], 1)
        self.assertTrue(all(v in {"pass", "fail", "unavailable", "not_run"}
                            for v in report["checks"].values()))
        output = json.dumps(report)
        for private in (str(self.base), self.root.name, self.outside.name, self.sentinel.name,
                        "fixture.bin", "amber-probe-", "private-error"):
            self.assertNotIn(private, output)
        self.assertEqual(self.outside.read_bytes(), b"outside original")

    def run_at_cleanup(self, mutate):
        real = probe._cleanup
        def hook(parts, chain, parent, directory, name, fixture, created, report):
            mutate(self.root / name)
            return real(parts, chain, parent, directory, name, fixture, created, report)
        with patch.object(probe, "_cleanup", side_effect=hook):
            return probe.probe(self.root)

    def child(self):
        children = list(self.root.glob("amber-probe-*"))
        self.assertEqual(len(children), 1)
        return children[0]

    def test_normal_cli_and_no_existing_file_changes(self):
        before = self.sentinel.stat()
        path = Path(probe.__file__).resolve()
        p = subprocess.run([sys.executable, str(path), "--scratch", str(self.root)],
                           capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, "")
        self.assertEqual(len(p.stdout.splitlines()), 1)
        report = json.loads(p.stdout)
        self.assertIn(report["status"], ("ok", "partial"))
        self.assert_report(report, report["status"], "removed")
        self.assertEqual(list(self.root.iterdir()), [self.sentinel])
        self.assertEqual(self.sentinel.read_bytes(), b"existing original")
        after = self.sentinel.stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns))

    def test_fixture_symlink_substitution_retains_both(self):
        moved = self.base / "moved-fixture"
        def mutate(child):
            (child / "fixture.bin").rename(moved)
            (child / "fixture.bin").symlink_to(self.outside)
        result = self.run_at_cleanup(mutate)
        self.assert_report(result, "blocked", "retained")
        self.assertTrue((self.child() / "fixture.bin").is_symlink())
        self.assertEqual(moved.read_bytes(), probe._PAYLOAD)

    def test_fixture_same_bytes_inode_substitution_retained(self):
        moved = self.base / "moved-fixture"
        def mutate(child):
            original = child / "fixture.bin"
            original.rename(moved)
            original.write_bytes(probe._PAYLOAD)
        result = self.run_at_cleanup(mutate)
        self.assert_report(result, "blocked", "retained")
        current = self.child() / "fixture.bin"
        self.assertNotEqual(current.stat().st_ino, moved.stat().st_ino)
        self.assertEqual(current.read_bytes(), moved.read_bytes())

    def test_hardlink_introduced_before_cleanup_retained(self):
        alias = self.base / "alias"
        result = self.run_at_cleanup(lambda child: os.link(child / "fixture.bin", alias))
        self.assert_report(result, "blocked", "retained")
        current = self.child() / "fixture.bin"
        self.assertEqual(current.stat().st_ino, alias.stat().st_ino)
        self.assertEqual(current.stat().st_nlink, 2)
        self.assertEqual(alias.read_bytes(), probe._PAYLOAD)

    def test_scratch_parent_substitution_retains_original(self):
        moved = self.base / "retained-scratch"
        def mutate(child):
            self.root.rename(moved)
            self.root.mkdir()
            (self.root / child.name).mkdir()
            (self.root / child.name / "fixture.bin").write_bytes(b"foreign occupant")
        result = self.run_at_cleanup(mutate)
        self.assert_report(result, "blocked", "retained")
        self.assertEqual((self.child() / "fixture.bin").read_bytes(), b"foreign occupant")
        original = next(moved.glob("amber-probe-*")) / "fixture.bin"
        self.assertEqual(original.read_bytes(), probe._PAYLOAD)
        self.assertEqual((moved / self.sentinel.name).read_bytes(), b"existing original")

    def test_nonprefix_fixture_mutation_is_retained(self):
        result = self.run_at_cleanup(lambda child: (child / "fixture.bin").write_bytes(b"foreign payload"))
        self.assert_report(result, "blocked", "retained")
        self.assertEqual((self.child() / "fixture.bin").read_bytes(), b"foreign payload")

    def test_unlink_failure_and_rmdir_failure(self):
        with patch.object(probe, "_supported", return_value=True), patch.object(
                probe.os, "unlink", side_effect=OSError("private-error")):
            result = probe.probe(self.root)
        self.assert_report(result, "blocked", "retained")
        child = self.child()
        self.assertEqual((child / "fixture.bin").read_bytes(), probe._PAYLOAD)
        (child / "fixture.bin").unlink()
        child.rmdir()
        with patch.object(probe, "_supported", return_value=True), patch.object(
                probe.os, "rmdir", side_effect=OSError("private-error")):
            result = probe.probe(self.root)
        self.assert_report(result, "blocked", "retained")
        self.assertEqual(list(self.child().iterdir()), [])

    def test_fsync_failure_is_not_authority(self):
        with patch.object(probe.os, "fsync", side_effect=OSError("private-error")):
            result = probe.probe(self.root)
        self.assert_report(result, "partial", "removed")
        for name in ("file_fsync", "directory_fsync"):
            self.assertEqual(result["checks"][name], "unavailable")
        self.assertEqual(list(self.root.iterdir()), [self.sentinel])

    def test_repeat_runs_close_descriptors(self):
        if not Path("/proc/self/fd").is_dir():
            self.skipTest("host fd accounting unavailable")
        count = len(os.listdir("/proc/self/fd"))
        for _ in range(8):
            result = probe.probe(self.root)
            self.assertIn(result["status"], ("ok", "partial"))
            self.assert_report(result, result["status"], "removed")
            self.assert_report(probe.probe(self.root / "missing"), "blocked", "not_created")
        self.assertEqual(len(os.listdir("/proc/self/fd")), count)

    def test_symlink_ancestor_rejected_without_writes(self):
        link = self.base / "link"
        link.symlink_to(self.root, target_is_directory=True)
        nested = self.root / "nested"
        nested.mkdir()
        result = probe.probe(link / "nested")
        self.assert_report(result, "blocked", "not_created")
        self.assertEqual(list(nested.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
