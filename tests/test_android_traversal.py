import contextlib
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import android_traversal as traversal


class TraversalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scratch = self.root / "private-scratch"
        self.scratch.mkdir()
        self.marker = self.scratch / "private-marker"
        self.marker.write_bytes(b"synthetic unchanged")

    def assert_safe(self, result):
        self.assertFalse(result["replacement_authorized"])
        self.assertEqual(result["cleanup"], "not_created")
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertNotIn(self.marker.name, json.dumps(result))
        self.assertEqual(self.marker.read_bytes(), b"synthetic unchanged")

    def test_strict_and_anchor_observe_without_writes(self):
        strict = traversal.diagnose(self.scratch)
        self.assertEqual(strict["status"], "ok")
        self.assertTrue(strict["anchor_ancestors_verified"])
        anchored = traversal.diagnose(self.scratch, anchor=self.root)
        self.assertEqual(anchored["status"], "partial")
        self.assertEqual(anchored["exact_names"], "pass")
        self.assertFalse(anchored["anchor_ancestors_verified"])
        for report in (strict, anchored):
            self.assertEqual(report["namespace_recheck"], "pass")
            self.assert_safe(report)
        self.assertEqual(list(self.scratch.iterdir()), [self.marker])

    def test_denied_root_localized_no_automatic_fallback(self):
        real = os.open
        def restricted(path, flags, *args, **kwargs):
            if path == "/":
                raise PermissionError(errno.EACCES, "private-error")
            return real(path, flags, *args, **kwargs)
        # Patch capability set as well because os.open is replaced by mock.
        with patch.object(traversal.os, "open", side_effect=restricted) as mocked:
            with patch.object(traversal.os, "supports_dir_fd", {mocked}):
                strict = traversal.diagnose(self.scratch)
                self.assertEqual(mocked.call_count, 1)
                anchored = traversal.diagnose(self.scratch, anchor=self.root)
        self.assertEqual((strict["stage"], strict["level"], strict["errno_category"]),
                         ("root_open", 0, "access_denied"))
        self.assertEqual(anchored["status"], "partial")
        self.assert_safe(strict)
        self.assert_safe(anchored)

    def test_symlink_and_wrong_spelling_below_anchor(self):
        alias = self.root / "alias"
        alias.symlink_to(self.scratch, target_is_directory=True)
        for target in (alias, self.root / "PRIVATE-SCRATCH"):
            result = traversal.diagnose(target, anchor=self.root)
            self.assertEqual(result["status"], "blocked")
            self.assert_safe(result)
        self.assertTrue(alias.is_symlink())

    def test_anchor_final_symlink_and_lexical_escape_refused(self):
        link = self.root / "anchor-link"
        link.symlink_to(self.scratch, target_is_directory=True)
        for target, anchor in ((link / "child", link), (self.scratch, self.scratch),
                               (self.root / "other", self.scratch),
                               (str(self.scratch) + "/../outside", self.root)):
            result = traversal.diagnose(target, anchor=anchor)
            self.assertEqual(result["status"], "blocked")
            self.assert_safe(result)

    def test_mount_identity_missing_and_crossing_refused(self):
        with patch.object(traversal, "_mount_id", side_effect=PermissionError(errno.EACCES, "private")):
            result = traversal.diagnose(self.scratch, anchor=self.root)
        self.assertEqual((result["status"], result["stage"]), ("blocked", "mount_identity"))
        with patch.object(traversal, "_mount_id", side_effect=[10, 11]):
            result = traversal.diagnose(self.scratch, anchor=self.root)
        self.assertEqual((result["status"], result["stage"]), ("blocked", "mount_boundary"))
        self.assert_safe(result)

    def test_anchor_substitution_detected(self):
        anchor = self.root / "anchor"
        anchor.mkdir()
        child = anchor / "scratch"
        child.mkdir()
        moved = self.root / "moved"
        real = traversal._walk
        calls = 0
        def swap(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                anchor.rename(moved)
                anchor.mkdir()
                (anchor / "scratch").mkdir()
            return real(*args)
        with patch.object(traversal, "_walk", side_effect=swap):
            result = traversal.diagnose(child, anchor=anchor)
        self.assertEqual((result["status"], result["stage"], result["errno_category"]),
                         ("blocked", "recheck", "namespace_changed"))
        self.assertTrue((moved / "scratch").is_dir())
        self.assert_safe(result)

    def test_opath_is_observation_not_exact_name_proof(self):
        result = traversal.diagnose(self.scratch, ancestor_mode="opath")
        if hasattr(os, "O_PATH"):
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["exact_names"], "unavailable")
        else:
            self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["anchor_ancestors_verified"])
        self.assert_safe(result)
        invalid = traversal.diagnose(self.scratch, anchor=self.root, ancestor_mode="opath")
        self.assertEqual(invalid["status"], "blocked")

    def test_cli_privacy_and_invalid_inputs(self):
        for args in (["--scratch", str(self.root / "missing")], ["--invalid", str(self.root)],
                     ["--scratch", str(self.root), "--ancestor-mode", "private-mode"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = traversal.main(args)
            self.assertEqual(code, 2)
            self.assertEqual(err.getvalue(), "")
            self.assert_safe(json.loads(out.getvalue()))
            self.assertNotIn("private-mode", out.getvalue())


if __name__ == "__main__":
    unittest.main()
