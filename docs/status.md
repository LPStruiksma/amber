# Integration status — INT 001
M1/V8 active. Supplied baseline acquired and fingerprinted in docs/baseline-manifest.md; all five Python and both shell syntax checks passed. No runtime tests. Source import pending privacy review and transfer mechanism; project attachment is canonical input for now. No open PRs at activation start.

## Authorized dispatch
- CORE: issue #2 F01. Inspect exact project attachment AMBER_baseline.zip; verify hashes, audit all scripts, inventory CLI/dependencies/schema and safety gaps. Deliver sanitized audit via scoped PR. If exact source unavailable, report blocker. Do not reconstruct or publish raw source without INT privacy review. No implementation yet.
- QA: issue #3 F11a. Independently inspect same archive and QA matrix; build synthetic fixture generators and initial non-destructive tests where possible. Record expected vs actual results, test commands, dependencies and limitations. Submit scoped PR; no personal fixtures. If source import needed for runtime tests, document that dependency; do not claim tests passed.
- INT: #1 owns import, CI, licensing review, integration. #4 F02 waits for audit and QA. PHOTO/VIDEO/SERVICE/UI deferred.

Two PR maximum pending integration. No production rollout. No AutoDev. User activates CORE and QA in separate project conversations, then INT.
