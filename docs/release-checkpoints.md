# Storage-first release checkpoints
Owner requested early usable releases due to immediate storage pressure (2026-12-03). This delivery overlay supplements ROADMAP.md and BACKLOG.md; it does not waive F02 freeze, safety contract or device/owner gates. Existing CORE/QA assignments continue until INT integration. No release is currently approved.

## R0 — Opportunity preview (read-only)
Deliver a manual Termux command that inventories eligible ordinary media, reports protected/unknown lineage separately, and estimates savings with clearly labeled uncertainty. Android read-only capability probe first; no ledger migration or media writes. Useful for choosing targets, saves zero bytes itself. Probe only synthetic disposable fixtures, then owner-approved read-only inventory. Avoid collecting private paths in repository.

## R1 — First usable manual photo MVP (priority)
Target ordinary supported JPEG, lossless coefficient optimization first (P01 pulled forward); retain conservative Q92 only for proven eligible lineage, if validated and owner-approved. No Motion/unknown trailers, HDR, unsupported metadata, new formats or background processing. Narrow manual folder/limit, one worker initially. Candidate-only engine, independent validation, minimum savings, explicit per-batch authorization, bounded scratch space, persistent identity/history and recovery. Dependencies: Android identity support, F03/F04/F05/F06 relevant scope, F07/F08/F10, minimal F09/F12 and applicable F11b; coefficient/pixel/metadata tests, synthetic crash and concurrency tests, physical device canary. If in-place authority remains unavailable, offer validated export to separate storage and owner-controlled original removal as an explicitly different workflow; no automated removal, no claimed savings until original space actually reclaimed. Unknown lineage may permit proven lossless only; no policy relaxation without explicit decision. Release only after gates; measure actual bytes saved and elapsed time, no quota.

## R2 — Manual video MVP
Ordinary supported H264 to HEVC, conservative existing CRF20 policy, configurable thresholds, original audio, validated timing/color/streams and full decode, bounded temporary space, charging/resource checks. Same replacement and recovery gates as R1; independent format and device tests. Pull minimal V01/V05/V06/V09 and validation ahead of adaptive optimization. Unknown lineage protected from lossy encoding. Separate export fallback if necessary.

## R3 — Complete manual optimizer (V8/V9/V10 incremental)
Restore validated legacy JPEG/PNG/GIF/video behavior, add lossless-first and calibrated adaptive improvements only where measurable; full M1 gates and remaining relevant M2/M3 gates. Unified CLI, reports, retry, history, no automatic background writes. Ship smaller format-specific increments where gates pass.

## R4 — Autonomous optimizer (V11)
Persistent queue, charging/thermal/free-space policies, reboot recovery, Gallery integration, seven-day device trial. Manual mode remains available. M4 core completion.
*Status 2026-12-13:* first slice is `tools/autopilot.py` (amber#71): charging and 50% battery gate, 45 min budget, dry-run job by default, `install --apply` as the owner's switch. Queue, thermal policy, reboot recovery check, Gallery integration and the seven-day device trial are still open.

## R5 — Intelligence and optional native (V12/V13)
Dashboard, forecasts, duplicate review without automatic deletion; native/ATLAS only if measurable advantage and independent gates.

## Immediate integration priorities
After current F06 round, prioritize Android capability probe and practical replacement/export decision, exact baseline source import and reproducible CI, then minimal lock/recovery/protection and photo vertical slice. Keep two PR limit. No claim that strict external writer exclusion is solved; if unavailable, present owner with explicit workflow choices rather than silently weaken safety. Read-only preview can precede full M1. No calendar or GB promises before device evidence. Existing legacy unattended optimizer pause recommendation remains.
