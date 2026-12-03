"""F03: pure policy resolution; no filesystem access or replacement authority."""
from dataclasses import dataclass, fields
from hashlib import sha256
import json
from types import MappingProxyType
from typing import Mapping


class ConfigError(ValueError):
    """Invalid, unsupported or stale policy."""


SCHEMA_VERSION = 1
_MAX_BYTES = 2**63 - 1
_THRESHOLD_DEFAULTS = {
    "photo_min_bytes": 6_000_000, "video_min_bytes": 20_000_000,
    "jpeg_saving_bps": 2000, "ai_jpeg_saving_bps": 300,
    "png_saving_bps": 500, "ai_png_saving_bps": 100,
    "video_saving_bps": 2500, "video_sample_headroom_bps": 500,
    "allow_app13": False, "ai_folders": (),
}
_RESOURCE_DEFAULTS = {
    "workers": 4, "png_timeout_seconds": 45, "png_opt_level": 1,
    "video_timeout_seconds": 3600, "video_sample_seconds": 5,
    "video_no_sample": False, "video_limit": 0, "poll_seconds": 45,
    "settle_seconds": 5, "max_per_cycle": 20,
}
# Conservative initial supported ranges; raising ceilings requires INT review.
_RESOURCE_RANGES = {
    "workers": (1, 8), "png_timeout_seconds": (1, 45),
    "png_opt_level": (0, 7), "video_timeout_seconds": (1, 3600),
    "video_sample_seconds": (1, 5), "video_limit": (0, 1_000_000),
    "poll_seconds": (10, 86400), "settle_seconds": (2, 86400),
    "max_per_cycle": (1, 20),
}
_MIN_KEYS = frozenset(_THRESHOLD_DEFAULTS) - {"allow_app13", "ai_folders"}
_CAP_KEYS = frozenset(_RESOURCE_RANGES) - {"poll_seconds", "settle_seconds", "png_opt_level"}
_CONFIG_KEYS = {"schema_version", "selected_profile", "operation_mode", "root_allowlist",
                "exclusions", "thresholds", "resource_limits"}
_DEPLOY_KEYS = {"schema_version", "root_allowlist", "exclusions", "minimum_thresholds",
                "maximum_resources", "allow_app13", "allow_preview"}
_CAPABILITIES = ("atomic_same_filesystem_replace", "durable_file_and_directories",
                 "exclusive_external_writer_authority", "recovery_ready", "shared_writer_lock")
_RETRY = {"max_attempts": 3, "initial_backoff_seconds": 60,
          "max_backoff_seconds": 3600, "provisional": True}


def _mapping(value, keys, label):
    if not isinstance(value, Mapping) or any(type(k) is not str or k not in keys for k in value):
        raise ConfigError(f"{label}: expected mapping with supported keys")
    return dict(value)


def _integer(value, lo, hi, label):
    if type(value) is not int or not lo <= value <= hi:
        raise ConfigError(f"{label}: expected integer in [{lo}, {hi}]")
    return value


def _boolean(value, label):
    if type(value) is not bool:
        raise ConfigError(f"{label}: expected boolean")
    return value


def _choice(value, choices, label):
    if type(value) is not str or value not in choices:
        raise ConfigError(f"{label}: unsupported value")
    return value


def _paths(value, label):
    if type(value) not in (list, tuple):
        raise ConfigError(f"{label}: expected path array")
    for path in value:
        if (type(path) is not str or not path.startswith("/") or
                any(part in ("", ".", "..") for part in path[1:].split("/")) or
                any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in path) or
                "\\" in path):
            raise ConfigError(f"{label}: expected canonical absolute non-root POSIX path")
    return tuple(sorted(set(value)))


def _within(path, roots):
    return any(path == root or path.startswith(root + "/") for root in roots)


def _threshold(key, value):
    if key == "allow_app13":
        return _boolean(value, key)
    if key == "ai_folders":
        return _paths(value, key)
    return _integer(value, 1 if key.endswith("_bytes") else 0,
                    _MAX_BYTES if key.endswith("_bytes") else 9999, key)


def _resource(key, value):
    if key == "video_no_sample":
        return _boolean(value, key)
    return _integer(value, *_RESOURCE_RANGES[key], key)


def _layer(value, label):
    data = _mapping({} if value is None else value, _CONFIG_KEYS, label)
    if "schema_version" in data:
        _integer(data["schema_version"], 1, 1, "schema_version")
    if "selected_profile" in data:
        _choice(data["selected_profile"], ("manual", "service", "photo_watch"), "selected_profile")
    if "operation_mode" in data:
        _choice(data["operation_mode"], ("inspect", "preview"), "operation_mode (replace disabled)")
    for key in ("root_allowlist", "exclusions"):
        if key in data:
            data[key] = _paths(data[key], key)
    for group, defaults, validator in (("thresholds", _THRESHOLD_DEFAULTS, _threshold),
                                       ("resource_limits", _RESOURCE_DEFAULTS, _resource)):
        values = _mapping(data.get(group, {}), defaults, group)
        data[group] = {k: validator(k, v) for k, v in values.items()}
    return data


def _deployment(value):
    data = _mapping({} if value is None else value, _DEPLOY_KEYS, "deployment")
    if "schema_version" in data:
        _integer(data["schema_version"], 1, 1, "schema_version")
    roots = _paths(data.get("root_allowlist", ()), "deployment roots")
    exclusions = _paths(data.get("exclusions", ()), "deployment exclusions")
    preview = _boolean(data.get("allow_preview", False), "allow_preview")
    app13 = _boolean(data.get("allow_app13", False), "deployment allow_app13")
    mins = {k: _threshold(k, v) for k, v in _mapping(
        data.get("minimum_thresholds", {}), _MIN_KEYS, "minimum_thresholds").items()}
    for k, v in mins.items():
        if k != "video_min_bytes" and v < _THRESHOLD_DEFAULTS[k]:
            raise ConfigError(f"{k}: deployment cannot lower legacy floor")
    caps = {k: _resource(k, v) for k, v in _mapping(
        data.get("maximum_resources", {}), _CAP_KEYS, "maximum_resources").items()}
    if caps.get("video_limit") == 0:
        raise ConfigError("maximum_resources.video_limit must be finite and positive")
    return roots, exclusions, preview, app13, mins, caps


@dataclass(frozen=True, slots=True, init=False)
class EffectivePolicy:
    """Immutable snapshot created by resolve_policy; not an authority credential.

    Python code is trusted: this prevents ordinary accidental mutation and
    unsupported construction, not deliberate use of reflection or private APIs.
    Re-resolve trusted inputs rather than copying or deserializing this object.
    """
    schema_version: int
    selected_profile: str
    operation_mode: str
    root_allowlist: tuple
    exclusions: tuple
    thresholds: Mapping
    resource_limits: Mapping
    retry_policy: Mapping
    protection_version: str
    engine_versions: Mapping
    capabilities_required: tuple
    deployment_limits: Mapping
    replacement_authorized: bool = False

    def __init__(self, *args, **kwargs):
        raise TypeError("use resolve_policy() to construct EffectivePolicy")

    def canonical_json(self):
        def plain(value):
            if isinstance(value, Mapping):
                return {k: plain(v) for k, v in value.items()}
            if isinstance(value, tuple):
                return [plain(v) for v in value]
            return value
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        return json.dumps(plain(values), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)

    @property
    def policy_id(self):
        return sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _reject_policy_state(self, state):
    raise TypeError("EffectivePolicy cannot be restored; re-resolve trusted inputs")


# Python 3.10's frozen/slotted dataclass transformation installs its own
# state-restoration method even when the class supplied one. Install our
# rejection guard on the final class, after decoration, on every version.
EffectivePolicy.__setstate__ = _reject_policy_state


def _resolved_policy(**values):
    """Private construction after validation; inputs are owned immutable values."""
    policy = object.__new__(EffectivePolicy)
    if values.keys() != {field.name for field in fields(EffectivePolicy)}:
        raise RuntimeError("internal policy fields mismatch")
    for key, value in values.items():
        object.__setattr__(policy, key, value)
    return policy


def resolve_policy(*, config=None, overrides=None, deployment=None):
    """Only supported constructor; deployment is trusted input, not capability proof.

    Owner minima can raise defaults. Only video_min_bytes may have a lower
    owner floor, and it changes the default only if config or overrides
    explicitly request a value at or above that floor. Every supplied layer
    must satisfy the floor even when a later layer would replace its value.
    """
    base, cli = _layer(config, "config"), _layer(overrides, "overrides")
    roots, denied, preview, app13, mins, caps = _deployment(deployment)
    profile = cli.get("selected_profile", base.get("selected_profile", "manual"))
    mode = cli.get("operation_mode", base.get("operation_mode", "inspect"))
    # An owner-approved lower video floor permits an explicit request; it
    # does not itself lower the default. All other numeric floors may only rise.
    floors = {k: mins.get(k, _THRESHOLD_DEFAULTS[k]) for k in _MIN_KEYS}
    thresholds = {**_THRESHOLD_DEFAULTS, **{k: max(_THRESHOLD_DEFAULTS[k], v) for k, v in floors.items()}}
    resources = dict(_RESOURCE_DEFAULTS)
    if profile == "service":
        resources.update(workers=1, poll_seconds=300, settle_seconds=180)
        thresholds["allow_app13"] = True
    if deployment is not None and not app13:
        thresholds["allow_app13"] = False
    for k, cap in caps.items():
        resources[k] = cap if k == "video_limit" and resources[k] == 0 else min(resources[k], cap)
    allowed = roots
    excluded = set(denied)
    # Validate each layer against the owner/hard constraints, even if overridden later.
    for layer in (base, cli):
        if layer.get("operation_mode") == "preview" and not preview:
            raise ConfigError("preview requires explicit deployment permission")
        if "root_allowlist" in layer:
            requested = layer["root_allowlist"]
            if deployment is not None and any(not _within(p, roots) for p in requested):
                raise ConfigError("root outside deployment scope")
            allowed = requested
        excluded.update(layer.get("exclusions", ()))
        for k, v in layer["thresholds"].items():
            if k in floors and v < floors[k]:
                raise ConfigError(f"{k}: below allowed minimum")
            if k == "allow_app13" and v and deployment is not None and not app13:
                raise ConfigError("APP13 not permitted by deployment")
            if k == "ai_folders" and deployment is not None and any(not _within(p, roots) for p in v):
                raise ConfigError("AI folder outside deployment scope")
            thresholds[k] = v
        for k, v in layer["resource_limits"].items():
            if k in caps and (v > caps[k] or (k == "video_limit" and v == 0)):
                raise ConfigError(f"{k}: exceeds deployment ceiling")
            resources[k] = v
    if mode == "preview" and (not preview or not allowed):
        raise ConfigError("preview requires deployment permission and nonempty scope")
    if any(not _within(p, allowed) for p in thresholds["ai_folders"]):
        raise ConfigError("AI folder outside effective roots")
    if profile == "service" and (resources["poll_seconds"] < 30 or resources["settle_seconds"] < 60):
        raise ConfigError("service poll/settle below legacy minima")
    if thresholds["video_saving_bps"] + thresholds["video_sample_headroom_bps"] >= 10_000 and not resources["video_no_sample"]:
        raise ConfigError("video savings plus sample headroom must be below 100%")
    # Nested values are immutable; include owner limits in digest, even if inactive.
    limits = MappingProxyType({"present": deployment is not None, "root_allowlist": roots,
        "exclusions": denied, "allow_preview": preview, "allow_app13": app13,
        "minimum_thresholds": MappingProxyType(dict(mins)), "maximum_resources": MappingProxyType(dict(caps))})
    return _resolved_policy(schema_version=SCHEMA_VERSION, selected_profile=profile,
        operation_mode=mode, root_allowlist=allowed, exclusions=tuple(sorted(excluded)),
        thresholds=MappingProxyType(thresholds), resource_limits=MappingProxyType(resources),
        retry_policy=MappingProxyType(dict(_RETRY)), protection_version="unimplemented",
        engine_versions=MappingProxyType({"photo": "unimplemented", "video": "unimplemented"}),
        capabilities_required=_CAPABILITIES, deployment_limits=limits, replacement_authorized=False)


def assert_current(policy, current):
    """Compare resolved snapshots; not proof of provenance or commit authority."""
    if type(policy) is not EffectivePolicy or type(current) is not EffectivePolicy or policy.policy_id != current.policy_id:
        raise ConfigError("stale or invalid effective policy")


def meets_savings(input_bytes, output_bytes, minimum_bps):
    """Exact threshold comparison; no float rounding or equal-size acceptance."""
    before = _integer(input_bytes, 1, _MAX_BYTES, "input_bytes")
    after = _integer(output_bytes, 1, _MAX_BYTES, "output_bytes")
    minimum = _integer(minimum_bps, 0, 9999, "minimum_bps")
    return after < before and (before - after) * 10_000 >= before * minimum
