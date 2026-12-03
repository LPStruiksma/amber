# Roadmap
M1 V8 Foundation (10–16h): migration, fingerprinting, locking, transactional recovery, retries, tests. Gate: preserve V7 behavior/history, recognize moves, prevent repeat lossy encoding, interruption/concurrency tests, protected fixtures byte-identical.

M2 V9 Photo (12–20h): lossless-first JPEG, metadata classification, calibrated perceptual and regional checks, PNG/GIF improvements, profiles. Gate: coefficient/pixel/animation preservation in lossless modes, calibrated quality, measurable benefit or retain Q92, fail closed.

M3 V10 Video (10–18h): representative samples, quality and stream validation, savings prediction, hardware feasibility. Gate: full decode, original audio, timing/color preservation, protected HDR, calibrated quality and savings; hardware optional.

M4 V11 Autonomy (8–14h): persistent queue, discovery, stability, power/thermal policies, recovery, Gallery refresh. Gate: seven-day physical device trial, no unrecovered failures, no routine manual commands. Core completion.

M5 V12 Intelligence (10–18h, optional): dashboard, forecasts, duplicate review, configuration. Gate: reconciled stats, clearly labeled estimates, hash-confirmed exact matches, no automatic deletion.

M6 V13 Native (16–32h, conditional): Android scheduling, MediaCodec, optional ATLAS integration. Gate: measurable benefit, no ATLAS regressions, history migration, physical device acceptance, standalone retained.

Estimates are rough engineering effort, not elapsed time. All releases require automated tests, disposable corpus, device canary and owner-approved rollout. No storage savings quota. See BACKLOG.md.

## Incremental delivery
See [storage-first release checkpoints](docs/release-checkpoints.md) for R0–R5 usable releases. Prioritize early manual photo/video value without waiving safety, platform or owner approval gates. Existing engineering milestones remain normative for full acceptance.
