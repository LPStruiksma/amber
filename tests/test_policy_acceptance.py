"""Independent F11b-a / A03 policy acceptance tests.

Run: PYTHONPATH=src python -m unittest discover -s tests -p test_policy_acceptance.py -v
Targets CORE's #9 announced API; import failure is a blocked gate, not a skip.
No media, filesystem fixture, encoder, or actual replacement is used.
Schema-dependent cases in docs/platform-capabilities.md remain pending until
CORE supplies exact field names. These are not a full A03/R05 pass.
"""
import hashlib
import json
import re
import unittest

from amber.policy import ConfigError, resolve_policy, assert_current


class PolicyAcceptance(unittest.TestCase):
    def test_default_and_empty_inputs_are_equivalent(self):
        default = resolve_policy()
        explicit = resolve_policy(config={}, overrides={})
        self.assertEqual(default.policy_id, explicit.policy_id)
        self.assertEqual(default.canonical_json(), explicit.canonical_json())

    def test_canonical_identity_is_sha256_of_serialization(self):
        policy = resolve_policy()
        canonical = policy.canonical_json()
        self.assertIsInstance(canonical, str)
        self.assertIsInstance(json.loads(canonical), dict)
        self.assertRegex(policy.policy_id, r"^[0-9a-f]{64}$")
        self.assertEqual(policy.policy_id,
                         hashlib.sha256(canonical.encode("utf-8")).hexdigest())

    def test_effective_policy_is_immutable(self):
        policy = resolve_policy()
        digest = policy.policy_id
        with self.assertRaises((AttributeError, TypeError)):
            policy.policy_id = "0" * 64
        self.assertEqual(policy.policy_id, digest)

    def test_unknown_keys_rejected_in_all_inputs(self):
        for layer in ("config", "overrides", "deployment"):
            with self.subTest(layer=layer):
                with self.assertRaises(ConfigError):
                    resolve_policy(**{layer: {"qa_unknown_field": True}})

    def test_invalid_input_container_types(self):
        for layer in ("config", "overrides", "deployment"):
            for value in (True, False, 0, 1, 1.5, "", "{}", [], [("x", 1)]):
                with self.subTest(layer=layer, value=value):
                    with self.assertRaises(ConfigError):
                        resolve_policy(**{layer: value})

    def test_non_string_mapping_keys_are_rejected(self):
        for layer in ("config", "overrides", "deployment"):
            with self.subTest(layer=layer):
                with self.assertRaises(ConfigError):
                    resolve_policy(**{layer: {1: "not a JSON object key"}})

    def test_equivalent_policy_is_current(self):
        policy = resolve_policy()
        # The announced assert_current API must not raise for equal identities.
        assert_current(policy, resolve_policy(config={}, overrides={}))


if __name__ == "__main__":
    unittest.main()
