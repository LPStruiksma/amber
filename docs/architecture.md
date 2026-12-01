# Proposed architecture (not frozen)
Shared policy and inspection layer, photo/video candidate engines, transaction coordinator, versioned ledger, CLI and service adapters. INT freezes contracts after F01. Candidate engines cannot replace originals directly. Coordinator owns locks, validation, source identity checks and commit/recovery. Dashboard read-only by default. Native integration optional.
