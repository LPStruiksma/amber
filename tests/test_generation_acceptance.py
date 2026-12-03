"""F11b-d: synthetic generation decisions, not provenance or commit authority."""
from dataclasses import FrozenInstanceError
import hashlib
from itertools import product
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from amber.generation import GenerationError, GenerationEvidence, evaluate_generation
from amber.identity import ContentId, IdentityError, inspect_source, revalidate_source


def content(raw):
    return ContentId("sha256", hashlib.sha256(raw).hexdigest(), len(raw))


# Independent truth table derived from frozen F02 section 3.
STATES = (
    ("known_original", "no"),
    ("native_committed", "no"), ("native_committed", "yes"),
    ("native_committed", "unknown"), ("verified_legacy", "no"),
    ("verified_legacy", "yes"), ("verified_legacy", "unknown"),
    ("unknown", "yes"), ("unknown", "unknown"),
)


class GenerationAcceptance(unittest.TestCase):
    def setUp(self):
        self.a = content(b"fixture-A")
        self.b = content(b"fixture-B")

    def test_complete_single_evidence_matrix(self):
        for lineage, history, operation in product(
                ("known_original", "native_committed", "verified_legacy", "unknown"),
                ("yes", "no", "unknown"), ("lossless", "lossy")):
            with self.subTest(lineage=lineage, history=history, operation=operation):
                proof = GenerationEvidence(self.a, lineage, history, "fixture-proof")
                if (lineage, history) not in STATES:
                    with self.assertRaises(GenerationError):
                        evaluate_generation(self.a, operation, evidence=[proof])
                    continue
                decision = evaluate_generation(self.a, operation, evidence=[proof])
                self.assertEqual((decision.lineage, decision.lossy_history), (lineage, history))
                self.assertIs(decision.allowed, operation == "lossless" or history == "no")
                self.assertEqual(decision.content_id, self.a)

    def test_all_ordered_pairs_conflict_and_replay(self):
        for left, right in product(STATES, repeat=2):
            with self.subTest(left=left, right=right):
                a = GenerationEvidence(self.a, *left, "left")
                b = GenerationEvidence(self.a, *right, "right")
                for operation in ("lossy", "lossless"):
                    d = evaluate_generation(self.a, operation, evidence=[a, b])
                    self.assertEqual(d, evaluate_generation(self.a, operation, evidence=[b, a, b]))
                    if left != right:
                        self.assertEqual(d.lineage, "unknown")
                        self.assertEqual(d.lossy_history, "yes" if "yes" in (left[1], right[1]) else "unknown")
                        self.assertIs(d.allowed, operation == "lossless")
                        if operation == "lossy":
                            self.assertEqual(d.reason_code, "generation.conflicting_evidence")
                    else:
                        self.assertEqual(d, evaluate_generation(self.a, operation, evidence=[a]))

    def test_cross_content_reference_conflict_and_isolation(self):
        a = GenerationEvidence(self.a, "known_original", "no", "shared")
        b = GenerationEvidence(self.b, "native_committed", "yes", "shared")
        c = GenerationEvidence(self.b, "native_committed", "yes", "different")
        for records in ([a, b], [b, a, a]):
            d = evaluate_generation(self.a, "lossy", evidence=records)
            self.assertFalse(d.allowed)
            self.assertEqual(d.reason_code, "generation.conflicting_evidence")
        self.assertTrue(evaluate_generation(self.a, "lossy", evidence=[a, c]).allowed)
        self.assertFalse(evaluate_generation(self.b, "lossy", evidence=[a, c]).allowed)

    def test_legacy_observations_are_not_provenance(self):
        legacy = [
            {"path": "/synthetic/a", "bytes": 9, "mtime_ns": 1, "outcome": "compressed-jpeg"},
            {"path": "/synthetic/a", "size": 9, "mtime_ns": 1, "saved": 4, "at": 1},
            {"path": "/synthetic/a", "size": 9, "mtime_ns": 1, "attempted": 1},
        ]
        for row, operation in product(legacy, ("lossy", "lossless")):
            with self.subTest(row=row, operation=operation), self.assertRaises(GenerationError):
                evaluate_generation(self.a, operation, evidence=[row])
        self.assertFalse(evaluate_generation(self.a, "lossy").allowed)
        self.assertTrue(evaluate_generation(self.a, "lossless").allowed)

    def test_real_move_copy_and_same_signature_replacement(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first, second = root / "first", root / "second"
            first.mkdir()
            second.mkdir()
            source = first / "a.bin"
            raw = b"fixture-A"
            source.write_bytes(raw)
            original = inspect_source(first, "a.bin", root_id="one")
            # Synthetic externally supplied proof, NOT an actual committed edge.
            proof = GenerationEvidence(original.content_id, "native_committed", "yes", "synthetic-edge")
            moved = second / "moved.bin"
            source.rename(moved)
            with self.assertRaises(IdentityError):
                revalidate_source(first, original)
            shutil.copyfile(moved, source)
            for directory, name, rid in ((first, "a.bin", "one"), (second, "moved.bin", "two")):
                current = inspect_source(directory, name, root_id=rid)
                self.assertEqual(current.content_id, original.content_id)
                self.assertEqual(evaluate_generation(current.content_id, "lossy", evidence=[proof]).reason_code,
                                 "generation.prior_lossy")
                self.assertTrue(evaluate_generation(current.content_id, "lossless", evidence=[proof]).allowed)
            old = source.stat()
            source.write_bytes(b"fixture-B")
            os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
            fresh = inspect_source(first, "a.bin", root_id="one")
            self.assertEqual(fresh.file_identity.size, old.st_size)
            self.assertEqual(fresh.file_identity.mtime_ns, old.st_mtime_ns)
            self.assertNotEqual(fresh.content_id, original.content_id)
            d = evaluate_generation(fresh.content_id, "lossy", evidence=[proof])
            self.assertFalse(d.allowed)
            self.assertEqual(d.lossy_history, "unknown")
            self.assertEqual(moved.read_bytes(), raw)
            self.assertEqual(source.read_bytes(), b"fixture-B")

    def test_digest_and_length_are_both_binding(self):
        proof = GenerationEvidence(self.a, "known_original", "no", "proof")
        for changed in (self.b, ContentId("sha256", self.a.digest, self.a.byte_length + 1)):
            self.assertFalse(evaluate_generation(changed, "lossy", evidence=[proof]).allowed)
        self.assertTrue(evaluate_generation(self.a, "lossy", evidence=[proof]).allowed)

    def test_invalid_nonmatching_evidence_fails_both_operations(self):
        good = GenerationEvidence(self.a, "known_original", "no", "good")
        for bad in (GenerationEvidence(self.b, "known_original", "no", "\x00"),
                    GenerationEvidence(self.b, "known_original", "no", "x", False),
                    GenerationEvidence(self.b, "unknown", "no", "bad"),
                    GenerationEvidence(ContentId("sha256", self.b.digest, -1), "known_original", "no", "bad")):
            for op in ("lossy", "lossless"):
                with self.subTest(bad=bad, op=op), self.assertRaises(GenerationError):
                    evaluate_generation(self.a, op, evidence=[good, bad])

    def test_no_stateful_promotion_or_accounting(self):
        proof = GenerationEvidence(self.a, "native_committed", "yes", "synthetic-edge")
        d = evaluate_generation(self.a, "lossless", evidence=[proof])
        self.assertTrue(d.allowed)
        self.assertEqual(d.lossy_history, "yes")
        self.assertFalse(evaluate_generation(self.a, "lossy", evidence=[proof]).allowed)
        self.assertFalse(evaluate_generation(self.a, "lossy").allowed)
        self.assertFalse(hasattr(d, "committed_savings_bytes"))
        with self.assertRaises(FrozenInstanceError):
            d.allowed = False


if __name__ == "__main__":
    unittest.main()
