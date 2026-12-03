import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import android_probe as probe


class AndroidProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sentinel = self.root / "private-synthetic-name.jpg"
        self.sentinel.write_bytes(b"untouched")

    def assert_private(self, report):
        encoded = json.dumps(report)
        self.assertNotIn(str(self.root), encoded)
        self.assertNotIn(self.sentinel.name, encoded)
        self.assertFalse(report["replacement_authorized"])

    def test_synthetic_success_preserves_existing_files(self):
        result = probe.probe(self.root)
        self.assertIn(result["status"], ("ok", "partial"))
        self.assertEqual(result["cleanup"], "removed")
        self.assertEqual(result["checks"]["full_hash"], "pass")
        self.assertEqual(result["checks"]["stable_stat"], "pass")
        self.assertEqual(result["checks"]["namespace_recheck"], "pass")
        self.assertEqual(list(self.root.iterdir()), [self.sentinel])
        self.assertEqual(self.sentinel.read_bytes(), b"untouched")
        self.assert_private(result)

    def test_invalid_missing_and_symlink_scratch(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for scratch in (None, "relative", "/", str(self.root) + "/..",
                        str(self.root) + "/", self.root / "missing", alias,
                        self.sentinel):
            with self.subTest(scratch=scratch):
                result = probe.probe(scratch)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["cleanup"], "not_created")
                self.assert_private(result)
        self.assertEqual(set(self.root.iterdir()), {alias, self.sentinel})

    def test_unavailable_platform_no_mutation(self):
        with patch.object(probe, "_supported", return_value=False):
            result = probe.probe(self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["checks"]["scratch_traversal"], "unavailable")
        self.assertEqual(list(self.root.iterdir()), [self.sentinel])

    def test_directory_collision_never_adopted(self):
        with patch.object(probe.uuid, "uuid4") as identifier:
            identifier.return_value.hex = "synthetic-collision"
            existing = self.root / "amber-probe-synthetic-collision"
            existing.mkdir()
            marker = existing / "keep"
            marker.write_bytes(b"foreign")
            result = probe.probe(self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["cleanup"], "not_created")
        self.assertEqual(marker.read_bytes(), b"foreign")
        self.assert_private(result)

    def test_partial_write_failure_cleans_owned_fixture(self):
        real_write = os.write
        count = 0

        def write_once(fd, data):
            nonlocal count
            count += 1
            if count == 1:
                return real_write(fd, data[:3])
            raise OSError("private-synthetic-error")

        with patch.object(probe.os, "write", side_effect=write_once):
            result = probe.probe(self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["cleanup"], "removed")
        self.assertEqual(list(self.root.iterdir()), [self.sentinel])
        self.assertNotIn("private-synthetic-error", json.dumps(result))

    def test_unexpected_entry_is_not_removed(self):
        real_cleanup = probe._cleanup

        def add_entry(parts, chain, parent, directory, name, fixture, created, report):
            marker = self.root / name / "foreign"
            marker.write_bytes(b"retain")
            return real_cleanup(parts, chain, parent, directory, name, fixture, created, report)

        with patch.object(probe, "_cleanup", side_effect=add_entry):
            result = probe.probe(self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["cleanup"], "retained")
        directories = list(self.root.glob("amber-probe-*"))
        self.assertEqual(len(directories), 1)
        self.assertEqual((directories[0] / "foreign").read_bytes(), b"retain")
        self.assertTrue((directories[0] / "fixture.bin").exists())
        self.assert_private(result)

    def test_procfs_unavailable_never_grants_authority(self):
        with patch.object(probe, "_mount", return_value=(False, "unknown")):
            result = probe.probe(self.root)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["checks"]["procfs_mount_id"], "unavailable")
        self.assertEqual(result["cleanup"], "removed")
        self.assert_private(result)

    def test_cli_errors_do_not_echo_private_arguments(self):
        for args in (["--unknown", str(self.root)], ["--scratch", str(self.sentinel)], []):
            with self.subTest(args=args):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = probe.main(args)
                self.assertEqual(code, 2)
                self.assertEqual(err.getvalue(), "")
                self.assert_private(json.loads(out.getvalue()))
                self.assertNotIn(str(self.root), out.getvalue())


if __name__ == "__main__":
    unittest.main()
