"""Actual child-process exit boundaries, generated JPEGs only."""
from pathlib import Path
import tempfile
import unittest
from tools import photo_replace_canary as c


class ReplaceCanaryTests(unittest.TestCase):
    def test_all_scenarios(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            sentinel = root/'existing.bin'
            sentinel.write_bytes(b'untouched')
            report = c.run(root, min_free_bytes=0)
            self.assertEqual(report['status'], 'ok')
            self.assertEqual(set(report['scenarios']), set(c.SCENARIOS))
            self.assertEqual(report['scenarios']['stop_before_rename']['observed'], 'prepared')
            self.assertEqual(report['scenarios']['stop_after_rename']['observed'], 'replaced_observed')
            self.assertEqual(report['scenarios']['changed_source']['observed'], 'conflict')
            self.assertFalse(report['replacement_authorized'])
            self.assertEqual(report['actual_reclaimed_bytes'], 0)
            self.assertEqual(list(root.iterdir()), [sentinel])
            self.assertEqual(sentinel.read_bytes(), b'untouched')

    def test_low_space_no_artifacts(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            report = c.run(root, min_free_bytes=10**30)
            self.assertEqual(report['reason'], 'low_space')
            self.assertEqual(list(root.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
