# QA 009 — F11b-c independent identity acceptance

INT 006 / #18, depends on F02 freeze and F05 (#17 / #19). Read-only observation subset of C01, C02, C05, C06 and C08. No destructive authority, production file access, source snapshot implementation or generation ledger. All fixtures newly generated synthetic binary data in disposable directories.

## Exact-head verification

CORE #19 pinned head `814fb20d0895db33905a4e45e6ec0d40a9a2179a`. Direct git ls-remote failed DNS. Fetched both files at the immutable commit via GitHub connector, manually transcribed full UTF-8 source to an isolated local test tree and verified using git hash-object before execution. Authored independent QA test file locally, executed it, published identical text in QA branch, fetched it back and checked Git blob match:

| File | Verified Git blob SHA-1 |
|---|---|
| src/amber/identity.py | cc777e6a4b58116629add5ac482b048997c3bfb9 |
| tests/test_identity.py | 97ffe328dfd8d14d6faec6ae1b931ce1bde1d2a7 |
| tests/test_identity_acceptance.py | 4926bb9654875af653b4db912944ba3a2c60b16b |

Python 3.13.5, Linux 6.18.64 x86_64; isolated default temp directory overlayfs, additional disposable fixture on /dev/shm tmpfs. No source changes. Executed:
- `PYTHONPATH=src python -m unittest discover -s tests -p test_identity.py -v`: Ran 7 tests in 0.011s; OK.
- `PYTHONPATH=src python -m unittest discover -s tests -p 'test_identity*.py' -v`: Ran 18 tests in 4.943s; OK (CORE 7/7, independent QA 11/11; zero failures, errors or skips). All three local Git blob hashes checked again after combined run.

## Independent cases

| Case | Result and scope |
|---|---|
| Full digest, descriptor metadata, observation UUIDs, chunk-size invariance | Pass; content equality, inode/device/link count, namespace parent and original bytes checked; size/mtime/ctime unchanged, atime deliberately not asserted |
| C01 actual external edit after observation | Pass; subprocess edits last four bytes, restores exact size/mtime, stale token rejected, edited bytes retained |
| C01 actual subprocess edit at all four hooks | Pass; after_open, after_chunk, after_hash, before_recheck, synchronous child completion makes ordering deterministic; changed bytes retained |
| C02 truncate/append during read | Pass; mutation detected and changed bytes retained |
| C02/C08 cross-root move and copy, unrelated replacement | Pass; same bytes equal ContentId but stale path token rejected, no recreation of removed source, unrelated bytes different identity |
| C02/C06 same-content leaf substitution with open descriptor | Pass; original retained inode and new occupant both unchanged |
| C05/C06 parent and root symlink substitution at before_recheck | Pass; reject and preserve both retained source and synthetic outside sentinel |
| C05 newly introduced hardlink | Pass; typed alias_unsafe, both names retained, no split |
| C05 lexical exclusion, sibling boundary, symlink escape, wrong spelling | Pass; exact path prefix boundary and no source mutation |
| C06 actual mount crossing | Pass; direct synthetic tmpfs root readable, traversal below /dev into separate /dev/shm device rejected with source.mount_crossing, fixture unchanged; host conditional test did not skip |
| Descriptor cleanup | Pass; 12 iterations of success, missing-file rejection and injected callback failure (36 calls), /proc/self/fd count unchanged |

The child-process mutations prove only the tested schedules are detected. They do not prove a stable snapshot under arbitrary external writes or exclude the final-window/held-descriptor risks characterized in QA 003/004. No F08 replacement attempted. No case-insensitive or normalization-folding filesystem exercised, no bind-mount same-device alias or mount namespace manipulation, no device tests, no power-loss or storage durability tests. Local Linux overlayfs/tmpfs observations only; Android/FUSE unsupported by current implementation. Directory read permission and trusted root/exclusion mapping required. Atime may change from reading. Mount IDs and inode observations are local, not durable global identity. No content generation provenance, deduped job authority, candidate or ledger commit implied by ContentId.

## Prior regressions / hygiene

Compared exact main tests/test_ledger.py blob 410d95bd6c9d1a78f565d88ee16deb75a32c6721 to #19 blob 212536f64eb9879494a484dddd03882d1609cc08 via connector: added contextlib.closing import and replaced four test-owned sqlite3.connect context managers with closing(connection) and nested connection transaction contexts. This matches QA 008 resource warnings and preserves transaction commit/rollback ordering by inspection. No runtime ledger/policy rerun on this activation: direct Git retrieval unavailable, full prior suites and modules not materialized into the isolated tree. Prior independent passes apply to earlier verified revisions only; INT should rerun on merged main when feasible. No claim warnings eliminated by execution.

## Disposition

Recommend INT accept F05 in its explicitly non-destructive Linux observation scope and this F11b-c subset, subject to INT review/integration. No new blocker identified in the tested scenarios; C01/C02/C05/C06/C08 full coordinator/lineage acceptance remains future work. C03/F08 hard blocked. No CI, no source import, no production changes, no deployment. Rollback: revert two QA-only files; no runtime or migration effects.
