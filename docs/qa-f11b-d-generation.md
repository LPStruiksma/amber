# QA 010 — F11b-d independent generation acceptance (2026-12-03)

INT 007, work #22, dependencies F02 freeze, F05 and F06 (#21/#23). Applicable decision-only subset of L04–L06/C08. No production provenance, encoder, ledger mutation, native transaction, source snapshot or commit authority. All data synthetic.

## Exact revision and executed evidence

CORE #23 pinned head `1d87c27d7946ae0b802b92827dd06621e92acbe2`. Direct git ls-remote failed DNS. Retrieved generation source, its tests and identity dependency at exact ref via GitHub connector, fully transcribed to isolated local tree, verified bytes with git hash-object. Authored and executed independent tests locally, published and fetched exact same blob on QA branch (commit da4a5de00137371bac082aed33ebe65c3689d2f5). Also transcribed and hash-checked prior CORE identity suite.

| File | Git blob SHA-1 |
|---|---|
| src/amber/generation.py | 9b9ead6183f813e66e3321009241df8890f01309 |
| src/amber/identity.py | cc777e6a4b58116629add5ac482b048997c3bfb9 |
| tests/test_generation.py | 9c11f1df64a1037e0d4ab2337f76c3c7a86da350 |
| tests/test_generation_acceptance.py | ff0a7ec8d197855c1691023cb76057ba79a39a14 |
| tests/test_identity.py | 97ffe328dfd8d14d6faec6ae1b931ce1bde1d2a7 |

Python 3.13.5, Linux 6.18.64 x86_64. Actual local commands from isolated tree:
- `PYTHONPATH=src python -m unittest discover -s tests -p test_generation.py -v`: Ran 8 tests in 0.001s; OK.
- `PYTHONPATH=src python -m unittest discover -s tests -p 'test_generation*.py' -v`: Ran 16 tests in 0.012s; OK, CORE 8/8, QA 8/8, zero failures/errors/skips.
- `PYTHONPATH=src python -m unittest discover -s tests -p test_identity.py -v`: Ran 7 tests in 0.017s; OK, exact pinned prior CORE identity suite. No independent prior identity suite, policy, ledger or baseline runtime rerun; full main tree not materialized. All generation test/source and identity dependency hashes confirmed again after runs. Total distinct executed methods across generation and CORE identity suites: 23/23, not full main or CI.

## Independent cases

| Case | Result |
|---|---|
| Complete single-evidence matrix | 24 lineage/history/operation combinations: valid explicit no-loss history only permits lossy; three invalid state pairs rejected for both operations; other valid states permit only conditional lossless |
| All ordered pairs of nine valid lineage/history states | 81 ordered pairs, both operations, duplicate/reversed replay; conflicting states fail lossy closed, preserve positive prior-loss evidence |
| Cross-content evidence reference reuse | Conflicting reuse blocks lossy; distinct references keep content history separate |
| Legacy observations | Photo processed, video completed and watcher attempt dicts rejected as provenance for either operation; missing evidence remains unknown |
| Actual move/copy with F05 | Synthetic file moved across two roots and copied; both identical content IDs retain supplied prior-loss decision, stale original token rejected; same-size/mtime edit at old path has new unknown content, not original history; all fixture bytes preserved except deliberate QA edit |
| Exact digest and byte length | Positive evidence does not transfer to different digest or length |
| Malformed unrelated records | Fail closed even alongside favorable valid evidence, for both operations |
| No stateful promotion/accounting | Lossless eligibility does not erase prior loss, missing proof remains unknown on next call, decision immutable, no committed savings field |

No new blocker identified in tested decision subset. **Recommend INT accept F06 pure generation eligibility and F11b-d subset.** The positive synthetic evidence tests deliberately assume trusted complete caller evidence; the module does not authenticate it. A caller could supply invented favorable proof or omit adverse evidence, so production callers must obtain evidence only via a future trusted provenance resolver, bind native claims to authenticated committed transactions, reconcile conflicts and revalidate. Real legacy observations cannot establish verified legacy history solely from paths/stat, outcomes or savings. Lossless permission is conditional on independent lossless proof and protection/policy/coordinator checks, not permission to encode or replace. No actual generation edge persistence, propagation after commits, path history lookup, duplicate-job enforcement, native accounting, physical device, CI or production execution. L04–L06/C08 full workflow gates remain open. No real media used. F08/C03 hard blocked. Rollback: revert two QA-only files; no runtime or migration effects.
