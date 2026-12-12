# AMBER
Adaptive Media Bitrate & Efficiency Refinement

Preserve what matters. Reclaim what doesn't.

AMBER is a safety-first local Android media optimizer. V7 is the reported working legacy baseline; its exact production sources have not yet been imported. No production-ready release is claimed here.

See [roadmap](ROADMAP.md), [backlog](BACKLOG.md), [agent protocol](AGENTS.md), and [safety contract](docs/safety-contract.md). Current milestone: M1/V8, baseline acquisition and audit. Core completion is V11; V12 optional, V13 conditional.

## Read-only storage map

Run `python tools/storage_map.py` in Termux to inventory shared storage without changing media. The default root is `/storage/emulated/0`; pass additional folders as positional arguments. The command includes the visible `Android/media`, `Android/data` and `Android/obb` areas, classifies media and other files, reads AMBER's existing journals, measures exact duplicate-media candidates, and reports estimated remaining Q92/HEVC opportunities. The full report is written locally to `storage-map.json`; nothing is uploaded. Q92 estimates use the local archive journal when available, otherwise the historical 20.7% measurement; HEVC estimates default to zero until the video journal has measured a ratio.

Example: `python tools/storage_map.py --root /storage/emulated/0 /storage/emulated/0/Download`.
