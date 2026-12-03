import hashlib
import json
import unittest
from dataclasses import FrozenInstanceError, fields, replace

from amber.policy import ConfigError, EffectivePolicy, assert_current, meets_savings, resolve_policy


class PolicyTests(unittest.TestCase):
    def test_legacy_defaults(self):
        p = resolve_policy()
        self.assertEqual(p.operation_mode, "inspect")
        self.assertFalse(p.replacement_authorized)
        self.assertEqual(dict(p.thresholds), {
            "photo_min_bytes": 6_000_000, "video_min_bytes": 20_000_000,
            "jpeg_saving_bps": 2000, "ai_jpeg_saving_bps": 300,
            "png_saving_bps": 500, "ai_png_saving_bps": 100,
            "video_saving_bps": 2500, "video_sample_headroom_bps": 500,
            "allow_app13": False, "ai_folders": (),
        })
        self.assertEqual(p.resource_limits["workers"], 4)
        s = resolve_policy(config={"selected_profile": "service"})
        self.assertEqual((s.resource_limits["workers"], s.resource_limits["poll_seconds"],
                          s.resource_limits["settle_seconds"]), (1, 300, 180))
        self.assertTrue(s.thresholds["allow_app13"])

    def test_strict_input(self):
        cases = [[], {"bogus": 1}, {"schema_version": True}, {"schema_version": 2},
                 {"selected_profile": []}, {"operation_mode": "replace"},
                 {"thresholds": None}, {"thresholds": {"jpeg_saving_bps": float("nan")}},
                 {"thresholds": {"jpeg_saving_bps": 2000.0}},
                 {"thresholds": {"allow_app13": 1}},
                 {"resource_limits": {"workers": True}}, {"resource_limits": {"workers": 9}},
                 {"resource_limits": {"video_timeout_seconds": float("inf")}},
                 {"resource_limits": {"video_limit": -1}},
                 {"thresholds": {"jpeg_quality": 80}}, {"replacement_authorized": True}]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ConfigError):
                resolve_policy(config=value)
        with self.assertRaises(ConfigError):
            resolve_policy(config={"resource_limits": {"workers": "4"}},
                           overrides={"resource_limits": {"workers": 2}})

    def test_deployment_scope_and_caps(self):
        owner = {"root_allowlist": ["/synthetic"], "exclusions": ["/synthetic/private"],
                 "allow_preview": True, "maximum_resources": {"workers": 2, "video_limit": 3},
                 "minimum_thresholds": {"jpeg_saving_bps": 3000}}
        p = resolve_policy(config={"operation_mode": "preview", "root_allowlist": ["/synthetic/sub"],
                                  "exclusions": ["/synthetic/sub/cache"]}, deployment=owner)
        self.assertEqual(p.root_allowlist, ("/synthetic/sub",))
        self.assertEqual(p.exclusions, ("/synthetic/private", "/synthetic/sub/cache"))
        self.assertEqual(p.resource_limits["workers"], 2)
        self.assertEqual(p.resource_limits["video_limit"], 3)
        self.assertEqual(p.thresholds["jpeg_saving_bps"], 3000)
        for override in ({"root_allowlist": ["/synthetic2"]}, {"resource_limits": {"workers": 3}},
                         {"resource_limits": {"video_limit": 0}}, {"thresholds": {"jpeg_saving_bps": 2000}},
                         {"thresholds": {"allow_app13": True}}, {"operation_mode": "replace"}):
            with self.subTest(override=override), self.assertRaises(ConfigError):
                resolve_policy(overrides=override, deployment=owner)
        with self.assertRaises(ConfigError):
            resolve_policy(config={"operation_mode": "preview"})
        with self.assertRaises(ConfigError):
            resolve_policy(deployment={"allow_preview": "true"})

    def test_video_explicit_override(self):
        owner = {"minimum_thresholds": {"video_min_bytes": 10_000_000}}
        self.assertEqual(resolve_policy(deployment=owner).thresholds["video_min_bytes"], 20_000_000)
        conf = {"thresholds": {"video_min_bytes": 10_000_000}}
        with self.assertRaises(ConfigError):
            resolve_policy(config=conf)
        self.assertEqual(resolve_policy(config=conf, deployment=owner).thresholds["video_min_bytes"], 10_000_000)
        with self.assertRaises(ConfigError):
            resolve_policy(deployment={"minimum_thresholds": {"photo_min_bytes": 1}})

    def test_paths_and_combinations(self):
        for path in ("relative", "/", "/synthetic/", "/synthetic/../outside", "//synthetic", "/a//b", "/a\x00b", "/a\\b"):
            with self.subTest(path=path), self.assertRaises(ConfigError):
                resolve_policy(config={"root_allowlist": [path]})
        with self.assertRaises(ConfigError):
            resolve_policy(config={"thresholds": {"ai_folders": ["/outside"]}, "root_allowlist": ["/synthetic"]})
        with self.assertRaises(ConfigError):
            resolve_policy(config={"selected_profile": "service", "resource_limits": {"poll_seconds": 10}})
        with self.assertRaises(ConfigError):
            resolve_policy(config={"thresholds": {"video_saving_bps": 9500}})

    def test_immutable_canonical_and_stale(self):
        config = {"root_allowlist": ["/synthetic/b", "/synthetic/a", "/synthetic/a"],
                  "resource_limits": {"workers": 2}}
        p = resolve_policy(config=config)
        q = resolve_policy(config={"resource_limits": {"workers": 2},
                                   "root_allowlist": ["/synthetic/a", "/synthetic/b"]})
        self.assertEqual(p.policy_id, q.policy_id)
        self.assertEqual(p.policy_id, hashlib.sha256(p.canonical_json().encode()).hexdigest())
        self.assertFalse(json.loads(p.canonical_json())["replacement_authorized"])
        config["resource_limits"]["workers"] = 8
        config["root_allowlist"].append("/outside")
        self.assertEqual(p.policy_id, q.policy_id)
        with self.assertRaises(FrozenInstanceError):
            p.operation_mode = "replace"
        with self.assertRaises(TypeError):
            p.thresholds["photo_min_bytes"] = 1
        with self.assertRaises(TypeError):
            p.deployment_limits["minimum_thresholds"]["photo_min_bytes"] = 1
        assert_current(p, q)
        with self.assertRaises(ConfigError):
            assert_current(p, resolve_policy(config=config))
        with self.assertRaises(ConfigError):
            assert_current(p, resolve_policy(config={"root_allowlist": list(p.root_allowlist),
                                                   "resource_limits": {"workers": 2}}, deployment={}))

    def test_no_accidental_mutation_or_unvalidated_construction(self):
        owner = {"root_allowlist": ["/synthetic"], "allow_preview": True,
                 "minimum_thresholds": {"video_min_bytes": 10_000_000},
                 "maximum_resources": {"workers": 2}}
        p = resolve_policy(deployment=owner)
        digest, canonical = p.policy_id, p.canonical_json()
        self.assertFalse(hasattr(p, "__dict__"))
        with self.assertRaises(TypeError):
            vars(p)
        with self.assertRaises(AttributeError):
            p.__dict__["operation_mode"] = "replace"
        with self.assertRaises((AttributeError, TypeError)):
            p.replacement_authorized = True
        with self.assertRaises(TypeError):
            p.__setstate__(["forged"])
        values = {f.name: getattr(p, f.name) for f in fields(p)}
        mutable = dict(p.thresholds)
        values["thresholds"] = mutable
        with self.assertRaises(TypeError):
            EffectivePolicy(**values)
        with self.assertRaises(TypeError):
            EffectivePolicy()
        with self.assertRaises(TypeError):
            replace(p, thresholds=mutable)
        mutable["photo_min_bytes"] = 1
        owner["root_allowlist"].append("/outside")
        owner["minimum_thresholds"]["video_min_bytes"] = 1
        owner["maximum_resources"]["workers"] = 8
        self.assertEqual(p.canonical_json(), canonical)
        self.assertEqual(p.policy_id, digest)
        self.assertFalse(p.replacement_authorized)
        self.assertEqual(p.thresholds["photo_min_bytes"], 6_000_000)
        self.assertEqual(p.root_allowlist, ("/synthetic",))
        self.assertEqual(p.deployment_limits["minimum_thresholds"]["video_min_bytes"], 10_000_000)
        self.assertEqual(p.resource_limits["workers"], 2)

    def test_restore_rejects_complete_forged_state_without_mutation(self):
        p = resolve_policy(deployment={"root_allowlist": ["/synthetic"],
                                       "allow_preview": True,
                                       "maximum_resources": {"workers": 2}})
        original = {f.name: getattr(p, f.name) for f in fields(p)}
        canonical, digest = p.canonical_json(), p.policy_id
        forged = dict(original)
        forged.update(schema_version=999, operation_mode="replace",
                      root_allowlist=("/outside",), replacement_authorized=True,
                      thresholds={"photo_min_bytes": 1}, resource_limits={"workers": 999})
        complete = [forged[f.name] for f in fields(p)]
        for state in (["forged"], complete, tuple(complete), forged, None):
            with self.subTest(state_type=type(state).__name__):
                with self.assertRaises(TypeError):
                    p.__setstate__(state)
                self.assertEqual(p.canonical_json(), canonical)
                self.assertEqual(p.policy_id, digest)
                for name, value in original.items():
                    self.assertIs(getattr(p, name), value)
                self.assertFalse(p.replacement_authorized)
                assert_current(p, resolve_policy(deployment={
                    "root_allowlist": ["/synthetic"], "allow_preview": True,
                    "maximum_resources": {"workers": 2}}))
        with self.assertRaises(TypeError):
            p.thresholds["photo_min_bytes"] = 1

    def test_threshold_floor_and_override_precedence(self):
        owner = {"minimum_thresholds": {"video_min_bytes": 10_000_000}}
        def video(value):
            return {"thresholds": {"video_min_bytes": value}}
        self.assertEqual(resolve_policy(deployment=owner).thresholds["video_min_bytes"], 20_000_000)
        self.assertEqual(resolve_policy(config=video(15_000_000), overrides=video(10_000_000),
                                        deployment=owner).thresholds["video_min_bytes"], 10_000_000)
        with self.assertRaises(ConfigError):
            resolve_policy(config=video(9_999_999), overrides=video(20_000_000), deployment=owner)
        with self.assertRaises(ConfigError):
            resolve_policy(overrides=video(19_999_999), deployment={})
        raised = {"minimum_thresholds": {"video_min_bytes": 30_000_000, "jpeg_saving_bps": 3000}}
        self.assertEqual(resolve_policy(deployment=raised).thresholds["video_min_bytes"], 30_000_000)
        self.assertEqual(resolve_policy(deployment=raised).thresholds["jpeg_saving_bps"], 3000)
        with self.assertRaises(ConfigError):
            resolve_policy(overrides=video(20_000_000), deployment=raised)
        with self.assertRaises(ConfigError):
            resolve_policy(deployment={"minimum_thresholds": {"jpeg_saving_bps": 1999}})
        with self.assertRaises(ConfigError):
            resolve_policy(overrides={"thresholds": {"jpeg_saving_bps": 1999}})

    def test_canonical_identity_compatible_with_original_f03(self):
        # Default digest captured from exact PR #12 pre-revision head.
        self.assertEqual(resolve_policy().policy_id,
                         "bde283fd91f65464aa12e44cf6445cb6c685cb3d42c68a4226b602e51fe7002a")

    def test_exact_savings(self):
        self.assertTrue(meets_savings(100, 80, 2000))
        self.assertFalse(meets_savings(100, 81, 2000))
        self.assertFalse(meets_savings(100, 100, 0))
        self.assertFalse(meets_savings(100, 101, 0))
        self.assertTrue(meets_savings(2**63 - 1, 2**63 - 2, 0))
        self.assertFalse(meets_savings(2**63 - 1, 2**63 - 2, 1))
        for args in ((0, 1, 0), (1, 0, 0), (1, 1, True), (100, 1, 10000)):
            with self.subTest(args=args), self.assertRaises(ConfigError):
                meets_savings(*args)


if __name__ == "__main__":
    unittest.main()
