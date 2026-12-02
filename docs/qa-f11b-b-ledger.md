# QA 006 — F11b-b independent ledger migration acceptance

Work #14, INT 005. Dependencies F01, F02 freeze, F04 (#13). Scope L01–L03 and applicable legacy/accounting part of L06; no ledger implementation, activation, real database, media access or replacement. This is a draft pending exact CORE implementation verification, not a migration acceptance pass.

## Provenance and executed evidence

Read the supplied AMBER_baseline.zip directly; independently computed SHA-256 for all seven entries, all matched docs/baseline-manifest.md. Read the CREATE TABLE declarations in both photo variants, both video variants and watcher. Transcribed exact table/column/type/constraint semantics into tests/test_ledger_acceptance.py (SQL whitespace and IF NOT EXISTS normalized for new fixture creation). Did not import or execute the legacy programs, which can mutate history during initialization. No original archive bytes or private data published.

Fixtures are newly generated SQLite databases with invented paths, timestamps and byte counts. Four tables across three database kinds:
- Photo: four processed rows (compressed JPEG, protected APP14 skip, PNG timeout, source-change skip); nullable updated timestamp; one optimizer_migrations marker. Old APP14 skip is intentionally retained alongside marker to detect accidental replay of deletion.
- Video: two completed rows, post-replacement size values and epoch-second timestamps, reported savings 1,000,000 + 600,000 = 1,600,000 bytes. These are historical reports, not proven native commits.
- Watcher: three seen rows, attempted 0 and 1, fractional first_stable epoch seconds, overlapping paths across stores. Attempt is not success.
- Empty schema for each kind. No media corresponding to the synthetic paths exists or is needed.

Executed fixture-only oracle in isolated temporary directories: Python 3.13.5, SQLite 3.46.1, Linux x86_64. Command: `python tests/test_ledger_acceptance.py FixtureOracle -v` (local filename under temporary tree). Actual runner: Ran 2 tests in 0.064s; OK. 2/2 pass, 0 failures/errors/skips. Both exact populated rows, user_version=0, integrity and empty schema checks passed. Locally executed file Git blob SHA-1 and fetched GitHub branch blob match `262bd3e56e4b7174d63a0bbed313fd97cbec7414`. No CORE ledger implementation was available at this stage.

## Independent tests drafted against CORE 005 announced API

CORE #13 announced Ledger.create/open, LedgerError, LegacySource(source_id, kind, path), summary/legacy_rows, import_legacy(sources, dry_run=False, fault=None), fault stages after_snapshot/after_row/before_commit. Test 7 migration methods once a pinned implementation and exact field semantics are available:
 
| ID | Scenario | Oracle |
|---|---|---|
| L01/L03/L06 | Dry run, full import, replay, reopen | No logical target mutation on dry run, exact reported 1.6 MB, no duplicate imports or summary changes on replay, original DB SHA256 unchanged |
| L02/L03 | Unknown source column in final batch member | Typed reject, no partial import, original byte identity |
| L02 | Existing target and unsupported target user_version | Reject without overwriting/reinitializing target |
| L02/L03 | Corrupt source in multi-source batch | Typed rejection and no partial target state |
| L03 | Injected exception at each announced boundary | Hook reached, rollback, reopen, successful retry and replay without duplicate events |
| L03 | Independent subprocess exits 73 at before_commit | Actual abrupt process termination, rollback after reopen, fresh import succeeds |
| L03/L06 | Same logical source ID with changed source snapshot | Reject without overwriting old history or modifying changed source |

Seven migration methods **not executed**, no implementation import attempted, zero claimed pass. Assertions are provisional where return/result field semantics are not yet finalized. No skip can satisfy a gate.

## Remaining schema-bound and platform acceptance

Before INT accepts F04, extend the suite using the concrete API to compare all ten source rows field-by-field, including exact raw outcome/timestamp/null, marker and independent source provenance; verify no verified content hash/edge/native savings inferred from any legacy observation; verify accounting row counts and idempotent source keys (same database with alternate ID or alias, distinct source same path), empty imports, malformed/null/negative/type-invalid fields quarantined without loss, unsupported source version/table/type/constraints and unknown/corrupt target schema. Test returned row ownership and immutability of persisted state. Verify dry-run actual read-only behavior, including target bytes when no active writer, not only logical summary. Test consistent committed WAL snapshot (do not copy raw live DB), uncommitted rows excluded, no source changes or legacy migrations invoked, and explicit source-identity reconciliation after change. Confirm target integrity and foreign-key checks. Test faults with preexisting imported history and post-commit acknowledgement/replay where supported, as well as schema setup interruption, ENOSPC and concurrent target writers as appropriate. Do not equate SQLite rollback after os._exit with physical power-loss durability. Schema activation, migration/legacy writer fencing, generation identity, actual coordinator commits, path moves, native committed transaction replay and safe device migration are future F07/F05/F06/F08 integration gates. This draft does not validate them.

Run both CORE and QA suites against exact pinned CORE head plus exact QA test blob, with independently recorded hashes, interpreter/SQLite versions, commands, results and explicit skipped cases. No implementation change by QA; keep draft until run and interface mapping complete. No new eligibility or destructive operation authorized. F08/C03 still blocked. No baseline optimizer runtime rerun, CI or Android tests. Rollback: revert these two QA-only files; no runtime or migration effects.

## QA 007 — independent exact-head execution (2026-12-02)

CORE #16 pinned head `302802610c4bb8f708492ce55db7508083b38b85`. QA #15 original head `16a8040855a051c626947f675eccea2320607cf3`. Direct Git clone failed DNS; retrieved pinned UTF-8 files through GitHub connector, transcribed into an isolated local test tree and verified using git hash-object. Exact executed blobs:

| File | Git blob SHA-1 |
|---|---|
| src/amber/ledger.py | 684292cf4dc5cdc8588f3dde1403562d8cf866fc |
| tests/test_ledger.py | 74c6c43cbcf7bab0cc9701ac16553629964d344d |
| original tests/test_ledger_acceptance.py | 262bd3e56e4b7174d63a0bbed313fd97cbec7414 |
| expanded tests/test_ledger_acceptance.py | d61ad8a050ea567fe35219b16fc5a7e815175a41 |

Python 3.13.5, SQLite 3.46.1, Linux 6.18.64 x86_64. Executed `PYTHONPATH=src python -m unittest discover -s tests -p 'test_ledger*.py' -v`.
- CORE suite alone: 8/8 pass in 0.116s.
- Original combined suite: 17/17 pass in 0.838s (8 CORE, 9 QA).
- Expanded combined suite: 22 methods in 1.001s, **21 pass, 1 failure, 0 errors/skips** (8/8 CORE, 13/14 QA). Expanded executed QA blob matches published commit b91ae5c3b7e9594dae5af706cfa28444e9125cce. No implementation edits. Some ResourceWarning messages for unclosed SQLite connections appeared in combined runs; likely test connection lifecycle (CORE tests use connection context manager without explicit close). Not independently attributed; report as test hygiene issue, not a proven production leak.

Passed independent checks include exact ten-row preservation and historical 1,600,000-byte savings separate from zero native commits, target byte identity on dry-run, replay and detached read copies, empty source imports, four invalid rows quarantined (including two NULL keys and a blob), WAL committed/uncommitted separation with main/WAL hashes unchanged, source preservation, unknown version/schema/corrupt source, exception rollback across three boundaries, and actual subprocess os._exit(73) before commit with successful reopen/retry.

### Blocking finding — L02/L06 logical target corruption

Strict regression `test_logical_target_corruption_rejected_on_open` failed: LedgerError not raised. The staging DB schema, row count and SQLite integrity check remain valid when an independent SQLite connection modifies only reported_saved_bytes for both video observations (+100 each), leaving raw_json and migration snapshot digest unchanged. A separate disposable two-row reproduction observed:
- Before: historical reported savings 1,600,000 bytes; native zero.
- After valid SQL modification: PRAGMA integrity_check returns ok.
- Ledger.open accepts database and summary silently reports 1,600,200 bytes.
- Reimport of the original source detects stored observations differ from snapshot and rejects, but open and summary already accepted inconsistent history.

This is logical consistency corruption, not a claim of malicious tamper resistance or spontaneous disk corruption. Under F02 section 8 and L02, an inconsistent staging ledger should fail closed rather than report inflated savings. Recommend CORE validate stored observations against bound snapshot identity and raw fields/dispositions/savings on open and relevant read/import boundaries, in a consistent read transaction. No reliance on a secret-free hash against deliberate coherent rewriting; controlled staging remains prerequisite. Do not weaken strict test or merge #15 before resolution/explicit INT disposition. No native committed accounting implemented; no actual media modified. QA recommends hold F04 integration pending CORE/INT review and rerun.

### Remaining limitations

WAL test deliberately leaves an uncommitted transaction open on synthetic source to verify snapshot behavior; this is not authorization to migrate with active legacy writers. SHM coordination bytes not compared. No power-loss/ENOSPC/concurrent target writer stress or target activation, actual device, CI or native commit accounting tests; these remain future gates as documented. Strict schema equivalence and local source identity assumptions remain CORE's documented limitations. All data synthetic; no production writes, media or personal databases. C03/F08 remain blocked. Rollback: revert two QA-only files.

## QA 008 — revised F04 exact-head independent regression (2026-12-03)

INT 005 authorization, #14 continuation. Pinned CORE #16 head `c687a5c3b47168defb7c1fdaa0c313fb9e485b60`, QA #15 pre-evidence head `73996c02dcff341c19b532a32eada2300010efd5`. Direct Git access failed DNS (git ls-remote). Retrieved all three files at immutable refs via GitHub connector, manually transcribed their complete UTF-8 content into an isolated local test tree; verified exact bytes by git hash-object both before and after execution. No test or implementation edits:

| File | Verified Git blob SHA-1 |
|---|---|
| src/amber/ledger.py | f09f9fa702477a451f2c1808022bfba3a464d261 |
| tests/test_ledger.py | 410d95bd6c9d1a78f565d88ee16deb75a32c6721 |
| tests/test_ledger_acceptance.py | d61ad8a050ea567fe35219b16fc5a7e815175a41 |

Python 3.13.5, SQLite 3.46.1, Linux 6.18.64 x86_64 GNU/Linux. Command: `PYTHONPATH=src python -m unittest discover -s tests -p 'test_ledger*.py' -v`. Actual output: Ran 24 tests in 1.334s; OK. CORE 10/10, independent QA 14/14, zero failures/errors/skips, exit 0. Original unchanged QA 007 strict corruption regression now passes; target bytes unchanged on rejection. New CORE tests exercised corruption on open, summary, legacy_rows, dry-run and import, and inconsistent derived savings even after recomputing the internal digest. Existing original preservation, exact raw history, quarantine, dry-run, replay, WAL snapshot, unknown/corrupt schemas, exception rollback and actual process exit before commit all passed again.

ResourceWarnings were observed in the combined run. Separate exact CORE-suite rerun with `PYTHONPATH=src PYTHONTRACEMALLOC=5 python -W always::ResourceWarning -m unittest discover -s tests -p 'test_ledger.py' -v`: 10/10 pass in 0.430s. Allocation traceback identifies four unclosed connections in tests/test_ledger.py lines 87, 118, 122, 220 (test-owned sqlite3.connect context managers without explicit close). Recommend CORE test hygiene follow-up; this evidence does not establish a production ledger leak. QA did not edit CORE's files.

**QA disposition:** prior L02/L06 logical accounting blocker resolved on this exact revision, recommend INT accept isolated staging F04 and F11b-b migration subset, subject to INT integration. Not full F11b, full native commit accounting, production activation or migration authority. Internal unkeyed digest/rederived values detect inconsistency, not deliberate coherent rewriting; controlled staging and quiesced legacy writers remain required. Full per-read validation scale unbenchmarked. No power-loss/ENOSPC/concurrent target writer stress, physical Android/CI tests, policy or baseline rerun in this activation. F05/F06/F07/F08 future gates and F08/C03 hard release block unchanged. No real media/database access, production changes, merge or deployment. Rollback: revert QA-only files. Historical failure above retained as characterization of old CORE revision.
