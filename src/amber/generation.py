"""F06 pure generation gate; decisions are not encoder or commit authority.

Only a future trusted provenance resolver may supply authoritative evidence.
The caller must supply all relevant evidence, not select favorable records.
No path/stat inference, persistent history, savings or media operations here.
"""
from dataclasses import dataclass
import re

from .identity import ContentId


class GenerationError(ValueError):
    """Malformed or unsupported generation request/evidence."""


_LINEAGES = frozenset({"native_committed", "verified_legacy", "known_original", "unknown"})
_HISTORIES = frozenset({"yes", "no", "unknown"})
_OPERATIONS = frozenset({"lossless", "lossy"})


@dataclass(frozen=True, slots=True)
class GenerationEvidence:
    content_id: ContentId
    lineage: str
    lossy_history: str
    evidence_ref: str
    provenance_version: int = 1


@dataclass(frozen=True, slots=True)
class GenerationDecision:
    content_id: ContentId
    operation: str
    lineage: str
    lossy_history: str
    allowed: bool
    reason_code: str


def _choice(value, choices):
    return type(value) is str and value in choices


def _validate_content(content):
    if (type(content) is not ContentId or type(content.algorithm) is not str or
            content.algorithm != "sha256" or type(content.digest) is not str or
            re.fullmatch(r"[0-9a-f]{64}", content.digest) is None or
            type(content.byte_length) is not int or content.byte_length < 0):
        raise GenerationError("generation.invalid_content_id")


def _validate_evidence(record):
    if type(record) is not GenerationEvidence:
        raise GenerationError("generation.invalid_evidence")
    _validate_content(record.content_id)
    if (not _choice(record.lineage, _LINEAGES) or
            not _choice(record.lossy_history, _HISTORIES) or
            type(record.provenance_version) is not int or record.provenance_version != 1 or
            type(record.evidence_ref) is not str or not record.evidence_ref.strip() or
            len(record.evidence_ref) > 1024 or
            any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in record.evidence_ref)):
        raise GenerationError("generation.invalid_evidence")
    # Unknown provenance cannot prove absence of loss. Known original denotes
    # explicit proof of no previous generation loss under AMBER's contract.
    if ((record.lineage == "unknown" and record.lossy_history == "no") or
            (record.lineage == "known_original" and record.lossy_history != "no")):
        raise GenerationError("generation.inconsistent_evidence")


def evaluate_generation(content_id, operation, *, evidence=()):
    """Resolve one exact content identity at the generation gate only.

    All supplied records are validated. Valid records for different content
    do not establish history for this content. Exact matching records are
    combined without order dependence. Differing lineages or histories are
    conservative conflicts; unknown evidence never promotes to known-no.
    Reused evidence references with inconsistent matching claims also conflict.
    Lossless permission is conditional on independent proof of losslessness,
    format protection, policy, identity, and all later coordinator gates.
    """
    _validate_content(content_id)
    if not _choice(operation, _OPERATIONS):
        raise GenerationError("generation.invalid_operation")
    if type(evidence) not in (tuple, list):
        raise GenerationError("generation.invalid_evidence_collection")
    matches = []
    references = {}
    ambiguous_refs = set()
    for record in evidence:
        _validate_evidence(record)
        signature = (record.content_id, record.lineage, record.lossy_history)
        prior = references.setdefault(record.evidence_ref, signature)
        if prior != signature:
            ambiguous_refs.add(record.evidence_ref)
        if record.content_id == content_id:
            matches.append(record)
    states = {(r.lineage, r.lossy_history) for r in matches}
    conflict = len(states) > 1 or any(r.evidence_ref in ambiguous_refs for r in matches)
    if not states:
        lineage, history = "unknown", "unknown"
    elif conflict:
        lineage = "unknown"
        history = "yes" if any(r.lossy_history == "yes" for r in matches) else "unknown"
    else:
        lineage, history = next(iter(states))
    if operation == "lossless":
        allowed, reason = True, "generation.lossless_permitted"
    elif conflict:
        allowed, reason = False, "generation.conflicting_evidence"
    elif history == "yes":
        allowed, reason = False, "generation.prior_lossy"
    elif lineage == "unknown" or history != "no":
        allowed, reason = False, "generation.unknown_history"
    else:
        allowed, reason = True, "generation.known_no_lossy_history"
    return GenerationDecision(content_id, operation, lineage, history, allowed, reason)
