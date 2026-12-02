"""Independent F11b-a / A03 policy acceptance tests.

Run: PYTHONPATH=src python -m unittest discover -s tests -p test_policy_acceptance.py -v
Targets CORE's #9 announced API; import failure is a blocked gate, not a skip.
No media, filesystem fixture, encoder, or actual replacement is used.
Bound to documented F03 API in PR #12. Full R05 retry integration is deferred.
A green suite is not proof of filesystem authority.
"""
import hashlib
import json
import unittest

from amber.policy import ConfigError, EffectivePolicy, resolve_policy, assert_current, meets_savings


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


    def test_strict_nested_schema(self):
        for layer in ("config", "overrides"):
            for bad in (
                {"schema_version": 2}, {"schema_version": True},
                {"thresholds": {"unknown": 1}},
                {"thresholds": {"jpeg_saving_bps": float("nan")}},
                {"thresholds": {"photo_min_bytes": True}},
                {"thresholds": {"video_min_bytes": 20_000_000.0}},
                {"thresholds": {"allow_app13": 1}},
                {"resource_limits": {"workers": False}},
                {"resource_limits": {"workers": 0}},
                {"resource_limits": {"workers": 9}},
                {"resource_limits": {"video_timeout_seconds": float("inf")}},
                {"resource_limits": {"png_timeout_seconds": 46}},
                {"resource_limits": {"video_limit": -1}},
                {"resource_limits": {"unknown": 1}},
            ):
                with self.subTest(layer=layer, bad=bad), self.assertRaises(ConfigError):
                    resolve_policy(**{layer: bad})
        for bad in ({"schema_version": 2}, {"allow_preview": 1},
                    {"minimum_thresholds": {"unknown": 1}},
                    {"maximum_resources": {"workers": True}},
                    {"maximum_resources": {"video_limit": 0}}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                resolve_policy(deployment=bad)

    def test_legacy_defaults_and_profile(self):
        p = resolve_policy()
        self.assertEqual(p.operation_mode, "inspect")
        self.assertFalse(p.replacement_authorized)
        for key, expected in {
            "photo_min_bytes": 6_000_000, "video_min_bytes": 20_000_000,
            "jpeg_saving_bps": 2000, "ai_jpeg_saving_bps": 300,
            "png_saving_bps": 500, "ai_png_saving_bps": 100,
            "video_saving_bps": 2500, "video_sample_headroom_bps": 500,
            "allow_app13": False,
        }.items():
            with self.subTest(key=key):
                self.assertEqual(p.thresholds[key], expected)
        for key, expected in {"workers": 4, "png_timeout_seconds": 45,
                              "png_opt_level": 1, "video_timeout_seconds": 3600,
                              "video_sample_seconds": 5, "video_no_sample": False,
                              "video_limit": 0, "poll_seconds": 45,
                              "settle_seconds": 5, "max_per_cycle": 20}.items():
            with self.subTest(key=key):
                self.assertEqual(p.resource_limits[key], expected)
        s = resolve_policy(config={"selected_profile": "service"})
        self.assertEqual((s.resource_limits["workers"], s.resource_limits["poll_seconds"],
                          s.resource_limits["settle_seconds"]), (1, 300, 180))
        self.assertTrue(s.thresholds["allow_app13"])

    def test_override_precedence_and_owner_floor(self):
        owner = {"root_allowlist": ["/qa"], "exclusions": ["/qa/private"],
                 "maximum_resources": {"workers": 3, "video_limit": 4},
                 "minimum_thresholds": {"jpeg_saving_bps": 3000}}
        p = resolve_policy(config={"resource_limits": {"workers": 1},
                                  "exclusions": ["/qa/cache"]},
                           overrides={"resource_limits": {"workers": 2},
                                      "exclusions": ["/qa/tmp"]}, deployment=owner)
        self.assertEqual(p.resource_limits["workers"], 2)
        self.assertEqual(p.resource_limits["video_limit"], 4)
        self.assertEqual(p.thresholds["jpeg_saving_bps"], 3000)
        self.assertEqual(set(p.exclusions), {"/qa/private", "/qa/cache", "/qa/tmp"})
        for bad in ({"resource_limits": {"workers": 4}},
                    {"resource_limits": {"video_limit": 0}},
                    {"thresholds": {"jpeg_saving_bps": 2999}},
                    {"thresholds": {"allow_app13": True}},
                    {"root_allowlist": ["/qa-other"]}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                resolve_policy(config=bad, overrides={"resource_limits": {"workers": 2}},
                               deployment=owner)

    def test_video_override_requires_owner_floor_and_explicit_request(self):
        owner = {"minimum_thresholds": {"video_min_bytes": 10_000_000}}
        override = {"thresholds": {"video_min_bytes": 12_000_000}}
        self.assertEqual(resolve_policy(deployment=owner).thresholds["video_min_bytes"],
                         20_000_000)
        with self.assertRaises(ConfigError):
            resolve_policy(overrides=override)
        self.assertEqual(resolve_policy(overrides=override, deployment=owner)
                         .thresholds["video_min_bytes"], 12_000_000)
        with self.assertRaises(ConfigError):
            resolve_policy(overrides={"thresholds": {"video_min_bytes": 9_999_999}},
                           deployment=owner)
        with self.assertRaises(ConfigError):
            resolve_policy(deployment={"minimum_thresholds": {"photo_min_bytes": 1}})

    def test_non_destructive_freeze_and_lexical_scope(self):
        owner = {"allow_preview": True, "root_allowlist": ["/qa"]}
        for deployment in (None, {}, owner):
            with self.subTest(deployment=deployment), self.assertRaises(ConfigError):
                resolve_policy(config={"operation_mode": "replace"}, deployment=deployment)
        for deployment in (None, {}, {"allow_preview": True}):
            with self.subTest(deployment=deployment), self.assertRaises(ConfigError):
                resolve_policy(config={"operation_mode": "preview"}, deployment=deployment)
        p = resolve_policy(config={"operation_mode": "preview"}, deployment=owner)
        self.assertFalse(p.replacement_authorized)
        for path in ("/", "relative", "/qa/../outside", "/qa//x", "/qa/.",
                     "/qa/", "/qa-other", "/qa/\x00"):
            with self.subTest(path=path), self.assertRaises(ConfigError):
                resolve_policy(config={"root_allowlist": [path]}, deployment=owner)
        with self.assertRaises(ConfigError):
            resolve_policy(config={"root_allowlist": ["/qa/a"],
                                   "thresholds": {"ai_folders": ["/qa/b"]}},
                           deployment=owner)

    def test_normalization_input_alias_and_nested_immutability(self):
        raw = {"root_allowlist": ["/qa/b", "/qa/a", "/qa/a"],
               "resource_limits": {"workers": 2}}
        owner = {"root_allowlist": ["/qa"], "maximum_resources": {"workers": 3}}
        p = resolve_policy(config=raw, deployment=owner)
        q = resolve_policy(config={"resource_limits": {"workers": 2},
                                   "root_allowlist": ["/qa/a", "/qa/b"]}, deployment=owner)
        digest = p.policy_id
        self.assertEqual(digest, q.policy_id)
        raw["root_allowlist"].append("/outside")
        raw["resource_limits"]["workers"] = 8
        owner["maximum_resources"]["workers"] = 8
        self.assertEqual(p.policy_id, digest)
        for mapping, key, value in ((p.thresholds, "photo_min_bytes", 1),
                                    (p.resource_limits, "workers", 8),
                                    (p.deployment_limits["maximum_resources"], "workers", 8),
                                    (p.retry_policy, "max_attempts", 99)):
            with self.subTest(key=key), self.assertRaises(TypeError):
                mapping[key] = value
        self.assertEqual(p.policy_id, digest)

    def test_no_mutable_instance_dict(self):
        p = resolve_policy()
        digest = p.policy_id
        self.assertFalse(hasattr(p, "__dict__"),
                         "frozen policy must not expose mutable instance dictionary")
        self.assertFalse(p.replacement_authorized)
        self.assertEqual(p.policy_id, digest)

    def test_policy_change_invalidates_old_identity(self):
        p = resolve_policy()
        q = resolve_policy(overrides={"resource_limits": {"workers": 2}})
        self.assertNotEqual(p.policy_id, q.policy_id)
        with self.assertRaises(ConfigError):
            assert_current(p, q)
        # Bind even inactive deployment constraints in the identity.
        a = resolve_policy(deployment={"maximum_resources": {"workers": 8}})
        b = resolve_policy(deployment={"maximum_resources": {"workers": 7}})
        self.assertEqual(a.resource_limits["workers"], b.resource_limits["workers"])
        with self.assertRaises(ConfigError):
            assert_current(a, b)

    def test_exact_savings_boundaries(self):
        for minimum in (0, 100, 300, 500, 2000, 2500, 9999):
            with self.subTest(minimum=minimum):
                before = 10_000
                after = before - minimum
                self.assertEqual(meets_savings(before, after, minimum), minimum > 0)
                self.assertFalse(meets_savings(before, after + 1, minimum))
        self.assertFalse(meets_savings(10, 11, 0))
        self.assertFalse(meets_savings(2**63 - 1, 2**63 - 2, 1))
        self.assertTrue(meets_savings(2**63 - 1, 2**63 - 2, 0))
        for args in ((0, 1, 0), (1, 0, 0), (True, 1, 0), (10, 1, 10000),
                     (10, 1, -1), (10, 1, 2.0), (2**63, 1, 0)):
            with self.subTest(args=args), self.assertRaises(ConfigError):
                meets_savings(*args)

    def test_inconsistent_sampling_policy(self):
        with self.assertRaises(ConfigError):
            resolve_policy(config={"thresholds": {"video_saving_bps": 9500}})
        p = resolve_policy(config={"thresholds": {"video_saving_bps": 9500},
                                   "resource_limits": {"video_no_sample": True}})
        self.assertTrue(p.resource_limits["video_no_sample"])
        self.assertFalse(p.replacement_authorized)


    def test_direct_construction_cannot_bypass_resolver(self):
        # CORE 004 explicitly announced resolver-only construction. This is
        # an accidental API misuse guard, not a hostile Python sandbox test.
        data = json.loads(resolve_policy().canonical_json())
        data["replacement_authorized"] = True
        data["thresholds"]["photo_min_bytes"] = 1
        with self.assertRaises((ConfigError, TypeError)):
            EffectivePolicy(**data)


if __name__ == "__main__":
    unittest.main()
