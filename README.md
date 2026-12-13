# AMBER
Adaptive Media Bitrate & Efficiency Refinement

Preserve what matters. Reclaim what doesn't.

AMBER is a safety-first local Android media optimizer. V7 is the reported working legacy baseline; its exact production sources have not yet been imported. No production-ready release is claimed here.

See [roadmap](ROADMAP.md), [backlog](BACKLOG.md), [agent protocol](AGENTS.md), and [safety contract](docs/safety-contract.md). Current milestone: M1/V8, baseline acquisition and audit. Core completion is V11; V12 optional, V13 conditional.

## Autopilot (R4 first slice, amber#71)
`python tools/autopilot.py run` shrinks new photos and videos while the phone charges, by running the existing `archive_shrink.py resave` and `video_shrink.py` on DCIM, Pictures, Download, Documents and Movies under `~/storage/shared` (override with `--folder`). It works only while charging with the battery at 50% or more, stops at a 45 minute budget or when charging stops, and goes on at the next pass through the tools' own journals. It is a dry run unless `--apply` is given. `install` registers one Android scheduled job (every 6 h, charging only; dry run), `install --apply` is the owner's one switch for real replacement, `uninstall` removes the job, `status` shows the last run, bytes freed, stop reason and next run. See `docs/status.md`.
