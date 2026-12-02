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
