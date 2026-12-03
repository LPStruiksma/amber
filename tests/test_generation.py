import hashlib
import unittest
from dataclasses import FrozenInstanceError

from amber.generation import (GenerationDecision, GenerationError, GenerationEvidence,
                              evaluate_generation)
from amber.identity import ContentId


def content(raw):
    return ContentId("sha256", hashlib.sha256(raw).hexdigest(), len(raw))


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.a = content(b"synthetic-a")
        self.b = content(b"synthetic-b")

    def evidence(self, lineage="known_original", history="no", ref="synthetic-proof", cid=None):
        return GenerationEvidence(self.a if cid is None else cid, lineage, history, ref)

    def test_unknown_and_unrelated_evidence(self):
        for evidence in ((), [self.evidence(cid=self.b)], [self.evidence("unknown", "unknown")],
                         [self.evidence("verified_legacy", "unknown")],
                         [self.evidence("native_committed", "unknown")]):
            with self.subTest(evidence=evidence):
                d = evaluate_generation(self.a, "lossy", evidence=evidence)
                self.assertFalse(d.allowed)
                self.assertEqual(d.reason_code, "generation.unknown_history")
                self.assertTrue(evaluate_generation(self.a, "lossless", evidence=evidence).allowed)

    def test_explicit_known_no_lossy_history(self):
        for lineage in ("known_original", "verified_legacy", "native_committed"):
            with self.subTest(lineage=lineage):
                d = evaluate_generation(self.a, "lossy", evidence=[self.evidence(lineage)])
                self.assertTrue(d.allowed)
                self.assertEqual((d.lineage, d.lossy_history), (lineage, "no"))
                self.assertEqual(d.reason_code, "generation.known_no_lossy_history")

    def test_repeat_lossy_and_lossless_gate(self):
        for lineage in ("native_committed", "verified_legacy", "unknown"):
            proof = self.evidence(lineage, "yes")
            lossy = evaluate_generation(self.a, "lossy", evidence=[proof])
            lossless = evaluate_generation(self.a, "lossless", evidence=[proof])
            self.assertFalse(lossy.allowed)
            self.assertEqual(lossy.reason_code, "generation.prior_lossy")
            self.assertTrue(lossless.allowed)
            self.assertEqual(lossless.lossy_history, "yes")
            self.assertEqual(lossless.reason_code, "generation.lossless_permitted")

    def test_exact_content_matches_copies_not_changed_bytes(self):
        proof = self.evidence("native_committed", "yes")
        copy = content(b"synthetic-a")
        self.assertEqual(self.a, copy)
        self.assertEqual(self.a.byte_length, self.b.byte_length)
        self.assertFalse(evaluate_generation(copy, "lossy", evidence=[proof]).allowed)
        different = evaluate_generation(self.b, "lossy", evidence=[proof])
        self.assertFalse(different.allowed)
        self.assertEqual(different.lossy_history, "unknown")
        # Same digest with different byte length is not the same ContentId.
        changed_length = ContentId("sha256", self.a.digest, self.a.byte_length + 1)
        self.assertEqual(evaluate_generation(changed_length, "lossy", evidence=[proof]).lossy_history, "unknown")

    def test_conflicts_order_independent_and_duplicates_idempotent(self):
        original = self.evidence()
        for other in (self.evidence("native_committed", "yes", "other"),
                      self.evidence("unknown", "unknown", "other"),
                      self.evidence("verified_legacy", "no", "other"),
                      self.evidence(cid=self.b)):
            with self.subTest(other=other):
                a = evaluate_generation(self.a, "lossy", evidence=[original, other])
                b = evaluate_generation(self.a, "lossy", evidence=[other, original, original])
                self.assertEqual(a, b)
                self.assertFalse(a.allowed)
                self.assertEqual(a.reason_code, "generation.conflicting_evidence")
                self.assertTrue(evaluate_generation(self.a, "lossless", evidence=[original, other]).allowed)
        self.assertEqual(evaluate_generation(self.a, "lossy", evidence=[original]),
                         evaluate_generation(self.a, "lossy", evidence=[original, original, self.evidence(ref="other")]))

    def test_invalid_content_and_operations(self):
        for bad in (None, {}, ContentId("md5", self.a.digest, 1), ContentId("sha256", "x"*64, 1),
                    ContentId("sha256", self.a.digest.upper(), 1), ContentId("sha256", self.a.digest, True),
                    ContentId("sha256", self.a.digest, -1), ContentId("sha256", self.a.digest, 1.0)):
            with self.subTest(bad=bad), self.assertRaises(GenerationError):
                evaluate_generation(bad, "lossless")
        for op in (None, [], "replace", "LOSSY"):
            with self.subTest(op=op), self.assertRaises(GenerationError):
                evaluate_generation(self.a, op)
        self.assertFalse(evaluate_generation(content(b""), "lossy").allowed)

    def test_invalid_evidence_including_legacy_observations(self):
        for bad in ({"path": "/synthetic/a", "outcome": "compressed-jpeg"},
                    self.evidence("unknown", "no"), self.evidence("known_original", "yes"),
                    self.evidence("legacy_observation", "no"), self.evidence(history="maybe"),
                    self.evidence(ref=""), self.evidence(ref="\n"), self.evidence(ref="x"*1025),
                    GenerationEvidence(self.b, "known_original", "no", "x", True),
                    GenerationEvidence(self.b, "known_original", "no", "x", 2)):
            for operation in ("lossless", "lossy"):
                with self.subTest(bad=bad, operation=operation), self.assertRaises(GenerationError):
                    evaluate_generation(self.a, operation, evidence=[self.evidence(), bad])
        for collection in (None, {}, "legacy", iter(())):
            with self.subTest(collection=collection), self.assertRaises(GenerationError):
                evaluate_generation(self.a, "lossy", evidence=collection)

    def test_immutable_decisions_and_no_stateful_promotion(self):
        proof = self.evidence()
        records = [proof]
        d = evaluate_generation(self.a, "lossy", evidence=records)
        self.assertIsInstance(d, GenerationDecision)
        records.clear()
        self.assertTrue(d.allowed)
        with self.assertRaises(FrozenInstanceError):
            d.allowed = False
        with self.assertRaises(FrozenInstanceError):
            proof.lossy_history = "yes"
        self.assertFalse(hasattr(d, "__dict__"))
        self.assertFalse(evaluate_generation(self.a, "lossy").allowed)


if __name__ == "__main__":
    unittest.main()
