# F02 — Independent QA acceptance contract (QA 002)

Status: proposed, pending INT freeze. Work: #4 / F02; dependencies F01, F11a; downstream F03–F12 and F11b. This is a behavioral oracle, not a competing API or implementation. Read with AGENTS.md, ROADMAP.md, BACKLOG.md, docs/safety-contract.md and docs/qa-f11a-results.md. Existing V7 workflow, policy and history must remain compatible; no expanded eligibility. Where implementation details are not yet agreed, CORE/INT must map the observable behaviors below to named interfaces, statuses and supported platform capabilities before freeze.

## 1. Test harness and universal oracle

Use independently hash-verified disposable baseline extraction for F11a, and synthetic/licensed disposable fixtures for new tests. No production paths, media, databases, logs or credentials. All destructive tests run in an isolated temporary root and use fresh copies. Record commit, tool versions, OS/filesystem, capabilities, fixture hashes, policy revision, command, exit result and test counts. Record skips explicitly; a required gate skipped or not run is NOT a pass. Separate characterization from strict acceptance suites; preserve F11a as an explicitly unsafe baseline record, never run it as a new engine safety oracle.

Observe original/source pathname, bytes (SHA-256), file identity (where reliable), meaningful metadata, candidate, transaction journal, ledger and retry state, not just return code. For a rejected candidate, the source must remain the same bytes and name/identity, including the latest independently written bytes if a concurrent edit already completed. Do not roll back external changes. Detect source disappearance/replacement without creating a new source or touching a replacement. No protected-media writes, even transient. No accepted ledger entry or savings accounting until proven commit. No silent failure or unsafe automatic retry. On successful commit, require correct validated candidate bytes at target, no changes to unrelated files, preserved required metadata and a single logical accounting event. Temporary artifacts must be safely cleaned or explicitly quarantined with recoverable state, never mistaken for originals. No mandatory permanent backup; transient recovery artifacts may be necessary if supported. Check hashes of all sibling and alias sentinels. Use deterministic barriers/fault hooks at boundaries, not timing-only sleeps; supplement with actual competing processes and device tests. Hooks must not bypass checks or alter normal ordering.

## 2. Source identity, classification, candidate and policy

| ID | Scenario | Required outcome |
|---|---|---|
| A01 | Ordinary supported source and valid smaller candidate | Candidate-only engine leaves source untouched; typed result records validated candidate and bound source identity; only transaction owner may commit |
| A02 | Protected/suspected Motion Photo, unknown trailer, unsupported multi-image or HDR; unreadable/malformed/ambiguous classification | Fail closed before destructive work, preserve source and protection reason, no success or lossy retry |
| A03 | Invalid policy, unknown fields/enums where safety matters, inconsistent thresholds, stale or mismatched policy revision | Reject before commit; validated immutable effective policy bound to attempt; no silent expansion of eligibility |
| A04 | Candidate absent, truncated, corrupt, larger/insufficient saving, wrong format, mismatched source token, tampered after validation, or validator timeout/error | Reject; no replace, no accepted savings; candidate cleanup/quarantine and typed reason |
| A05 | Candidate engine attempts source mutation or uses source as output | Contract violation; fail test, no release; orchestration must enforce candidate-only ownership and isolated output |
| A06 | JPEG metadata/orientation/ICC/color, PNG decoded pixels and metadata, GIF rendered frames/disposal/loop/timing, video full decode/timing/color/audio | Preserve required properties; unsupported/ambiguous validation rejects. Lossless mode exact appropriate representation; lossy mode only within approved policy. No new conversions except existing H264→HEVC policy |
| A07 | Source token or candidate used across another job, policy generation, path identity or transaction | Reject replay/mismatch; no source write or accepted accounting |

A source token must capture a content-sensitive identity derived from a consistent source snapshot plus relevant file identity/metadata and protection decision. Size/mtime are optimization hints, not sufficient identity. Reading a source while it changes is not proven stable merely by equal before/after stat; snapshot or writer exclusion assumptions must be explicit. Candidate validation must refer to the exact bytes that are committed; a candidate path alone is insufficient. Exceptions, crashes and unsupported cases must not be encoded as success or ordinary eligible skips. Typed outcomes must distinguish protected, changed/conflict, policy/validation reject, transient, permanent, committed, already processed, and recovery/uncertain cases (names left to CORE).

## 3. F05/F07/F08 — concurrency and namespace safety

| ID | Injection | Required outcome |
|---|---|---|
| C01 | After candidate creation, change source bytes and restore exact size and ns mtime (F11a JFIF density-byte interleaving), for manual and service entry points | Strict reject-and-preserve: changed bytes remain at source, no candidate overwrite, no accepted ledger/savings. This replaces the legacy unsafe-behavior assertion only in the new-engine suite |
| C02 | Edit source with changed mtime/size; same-content inode replacement; source removed or renamed away; new unrelated inode placed at same pathname | Reject stale token or require fresh attempt from current source; do not recreate or overwrite missing/replaced source |
| C03 | External writer changes source after final content check, immediately before replacement; also hold writable descriptor across attempted commit | No overwrite of external changes or loss of acknowledged writes. If exclusion cannot be proven, refuse destructive replacement; return explicit unsupported/unsafe or conflict, retain source |
| C04 | Two actual AMBER processes (manual/service), same source via canonical path or alias, simultaneous discovery and commit; competing different sources | At most one eligible commit per source generation, no double lossy encode or duplicate ledger event; lock ownership verified and unrelated work does not corrupt state |
| C05 | Final component symlink, parent symlink swapped, hard link (including candidate alias), path traversal, source and candidate same inode; case/normalization aliases where supported | Reject ambiguous or unsupported namespace/alias before writes; no target or out-of-root mutation, no split hardlink semantics without explicit policy; lock identity cannot be bypassed via alias |
| C06 | Source/candidate rename or substitution after validation; path parent replaced; mount/device boundary, unsupported filesystem semantics | Reject or prove safe binding using supported platform primitives; no copy/unlink fallback presented as atomic replacement |
| C07 | Lock busy, owner killed, stale lock, reused PID, incorrect ownership, concurrent recovery | Non-owner never releases or steals live lock; stale recovery only on proof of ownership/liveness and journal reconciliation; ambiguous lock/recovery fails closed |
| C08 | Same file moved between scan and claim or after completed optimization; different bytes occupy old location | Preserve prior generation history via reliable content identity, new path recognized without repeat loss; do not attach history to unrelated replacement |

**Hard gate C03:** cooperative AMBER locks, stat/hash checks immediately before rename, atomic rename, fsync, and ordinary advisory locks do not independently guarantee exclusion of noncooperating external writers. A deterministic hook after the last check must exercise this window. A write through an already-open descriptor can also be lost from the visible pathname when rename swaps in another inode. A successful test for a few schedules is not proof of exclusion. CORE must identify a supported enforcement mechanism and threat model (including namespace races and already-open descriptors), or disable destructive commits in environments where exclusion cannot be established. No claim that a post-replace hash, journal, or check-and-rename sequence closes this window. Do not demand impossible universal exclusion on ordinary Android shared storage while allowing an unsafe implementation: fail closed is an acceptable safety result, but not fulfillment of the destructive-feature availability goal. INT must explicitly decide supported mode/platform; F08 remains blocked until verified safe capability. No owner-approved real-media rollout before this gate and device evidence.

## 4. F08/F11b — transaction and recovery matrix

Names below are conceptual observable boundaries, not prescribed state enums. CORE must specify durable ordering, fsync semantics and recovery transitions for each. Inject failures both before and after each durable transition; include hard process termination rather than exception-only simulation. Exercise on every supported filesystem, with power-loss durability separately qualified (process kill alone cannot prove it).

| ID | Boundary/failure | Acceptance oracle after restart/recovery |
|---|---|---|
| T01 | Before/after claim or candidate creation, encode failure/timeout, ENOSPC, permission denied | Original untouched; no accepted event; abandoned candidate safe to clean only if ownership proven |
| T02 | Candidate complete but before/after validation, or validation fails | Original untouched; no invalid candidate may be promoted |
| T03 | Before/after durable intent, candidate flush failure, journal write/flush failure, lock lost | No commit without durable required intent and valid lock/capability; recover or quarantine without guessing |
| T04 | After durable intent, before replace; replacement fails (including EXDEV) | Original untouched if still same generation; no success; no unsafe copy fallback; recover/retry only after reconciliation |
| T05 | Replacement returns success then process dies before journal/ledger update | Reconcile only on positive evidence tying committed bytes and identity to intended transaction; one logical commit/accounting event. Unknown/third-party state is quarantined, never overwritten |
| T06 | After replace before/after directory durability boundary, fsync error | Report uncertain until reconciled; do not claim durable success prematurely; no auto-reencode. Qualify durability by actual platform guarantees |
| T07 | Ledger unavailable/locked/full; commit acknowledgement lost; after ledger write before journal completion | Idempotent replay, no duplicate events/savings; durable unresolved transaction blocks further destructive work on that source |
| T08 | During cleanup/recovery; recovery repeated twice or invoked concurrently | Idempotent terminal state; no original deletion; no orphan promotion; only owned artifacts removed; no additional savings |
| T09 | Recovery encounters tampered candidate, unknown journal version, corrupt journal, missing/third-party target or ambiguous commit evidence | Stop/quarantine with diagnostic; never invent successful outcome, restore stale bytes over user changes, or retry destructively |

At each restart assert current source digest is a permissible state under the injected schedule (original, independently edited original, or *proven* committed candidate). Never accept truncated, missing or unrelated-overwritten source. Verify no reference to a temporary path is recorded as a committed source. For each filesystem document atomicity and durability claims independently; if platform cannot support required semantics, disable destructive mode there. Distinguish process-crash test results from actual power interruption/durability evidence.

## 5. F04/F05/F06 — ledger, migration and generation protection

| ID | Scenario | Required outcome |
|---|---|---|
| L01 | Sanitized representative V7 ledger covering successes/skips/errors, history, file metadata and savings | Migration preserves meaningful legacy history and compatible workflow; compare explicit field mapping, counts and reconciled totals; no reset, reinterpretation or fabricated fingerprint |
| L02 | Empty, old supported version, malformed/corrupt, unsupported newer version | Supported versions migrate deterministically; unknown/corrupt fails closed without altering original ledger or enabling destructive mode |
| L03 | Migration interrupted before/after each durable step, low space, concurrent old/new process | Old or fully migrated usable state, or explicit blocked recovery; never partially usable unsafe schema; idempotent restart; incompatible writers fenced |
| L04 | Completed lossy generation rescan, restart, rename/move, duplicate path/alias, manual/service overlap | No repeat lossy encode; recognized provenance and no double-counted savings. Copies may be tracked separately but must inherit generation-loss protection where content matches |
| L05 | Source genuinely edited, distinct content with same size/mtime, legacy row lacking reliable hash | Distinguish verified new generation from stale identity; unresolved legacy provenance must not authorize repeated lossy encoding. Conservative skip/manual review until evidence; preserve historical records |
| L06 | Committed candidate matches another transaction's content; retries/recovery replay | Identity and transaction ID distinguish logical commits; unique idempotent accounting; no global content deduplication/deletion |

Migration fixture must derive schema and representative cases from audited source, not a fabricated schema; do not publish personal rows. CORE/INT must define migration and rollback compatibility, including prohibition on older writers after schema change unless explicitly compatible. Test rollback on disposable copies; never silently roll back data history or resurrect destructive eligibility.

## 6. F09/F10/F12 and service-facing behavior

| ID | Scenario | Required outcome |
|---|---|---|
| R01 | Protected, unsupported, permanent validation/policy rejection | No automatic retry under unchanged source/policy; stable explicit protection/reject reason |
| R02 | Transient dependency failure, resource pressure, lock busy | Bounded retry/backoff under validated policy; no tight loops; persistent attempt state across restart; deterministic clock in tests |
| R03 | Source changed or token stale | Discard stale candidate; fresh classification/token on any later attempt, not blind retry of old commit |
| R04 | Commit uncertain, migration pending, unreconciled journal, unsafe platform | Block destructive retry until positively reconciled or explicitly supported; do not relabel as transient success |
| R05 | Retry limit reached, policy version change, source generation changes | Explicit terminal/deferred state; only justified new eligibility under validated policy; no override of protection registry |
| R06 | Service interruption/cancel/low space during work | Same transaction rules as manual entry, no partial source or abandoned accepted accounting; startup recovery before destructive processing |
| R07 | Diagnostics, malformed paths/messages, exception details | Typed reason and safe aggregate telemetry; no personal paths/media/EXIF/db/logs/credentials published; explicit distinction between savings estimate and realized commit |

## 7. Freeze and release gates

- F02 freeze: INT reviews CORE interface against this independent oracle; every required ID mapped to an owner/interface and planned test, with supported-platform/external-writer guarantee explicit. Missing or conflicting semantics block freeze unless INT records a conservative non-destructive scope and unresolved release gate. Documentation review is not runtime validation.
- F03/F04/F05/F07/F08 precede destructive processing per backlog. F11b requires strict automated tests for A/C/T/L/R applicable to M1, with reproducible evidence, protected fixture byte identity, legacy history and move/repeat-loss tests. Unimplemented functionality stays disabled; green F11a characterization cannot waive C01 or C03. No known protected modifications; no unresolved destructive failure.
- Later media gates retain ROADMAP requirements: exact coefficient/pixel/animation preservation in lossless modes, calibrated lossy checks and full video decode/audio/timing/color, representative fixtures, measured savings or keep source; no new eligibility without review. Seven-day device trial belongs to M4, not a substitute for M1 gates.
- All releases require automated tests, disposable corpus, physical device canary and owner-approved rollout. Android/Termux/Gallery and actual storage capability tests must be reported separately. If a capability is unavailable, state which gate is blocked; do not silently skip. No optimization on real media during QA.

## Evidence, limitations and rollback

QA 002 is a documentation-only independent specification. No new runtime tests, CI, physical device tests, implementation, media writes or rollout claimed. Historical reproduction is documented in docs/qa-f11a-results.md; current INT status accepts it as characterization only. Exact installed-device source equivalence and platform writer-exclusion capability remain unverified. Proposed test IDs and conservative reject/quarantine semantics are QA decisions for INT/CORE review, not frozen API names. Review CORE draft once available; any discrepancies should be reported to #4 before freeze. Rollback: revert this single documentation file; no runtime or migration effects.
