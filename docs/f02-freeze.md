# INT 003 — F02 contract freeze v1
The merged CORE and QA documents are normative together, subject to this decision. Freeze logical interfaces for non-destructive foundation implementation only; concrete Python types/SQL schema remain work-item deliverables. F08 destructive availability and C03 remain open hard gates. No Android shared-storage writer-exclusion mechanism has been demonstrated. No user consent, advisory lock or hash check substitutes for authority. Do not silently relax this gate. If no feasible mechanism exists, owner must decide alternative output workflow or revised risk contract before production replacement.

Approve serialized coordinator, immutable full SHA256 identity, candidate-only engines, explicit replace opt-in, read-only scan, typed JSONL outcomes, conservative unknown lineage (may block most existing lossy opportunities; measure before rollout), migration preserving original DB, and legacy 20 MB video default with validated explicit overrides. Retry timings provisional until F09. No expansion of eligibility. Contract version 1; incompatible changes require INT review.

## Acceptance ownership / planned tests
- A01,A04,A05,A07: F08 candidate binding and coordinator; QA isolated candidate mismatch/mutation tests. A02: F10 protected fixtures; A03: F03 invalid config and stale policy tests; A06: PHOTO/VIDEO validators and F11b format tests.
- C01,C02,C05,C06: F05/F08 descriptor/token/namespace tests; C03: F07/F08 platform capability and final-window/held-fd tests, refuse absent proof; C04,C07: F07 competing processes and lock lifecycle; C08: F05/F06 move/copy tests.
- T01–T09: F08/F04/F11b fault injection before/after durable boundaries, recovery and idempotent accounting; unsupported durability blocks replacement.
- L01–L03: F04 synthetic legacy schema migration, interruption and unknown versions; L04–L06: F05/F06/F04 generation and accounting tests.
- R01,R05: F09/F10 policy/retry tests; R02,R03: F09 bounded retry and fresh token; R04,R06: F08/F09 recovery/cancel; R07: F12 privacy-safe diagnostics.
All 37 IDs remain required as applicable; no skipped gate counts as passed. QA independently reviews implementation. F02 freeze is design acceptance, not runtime proof.
