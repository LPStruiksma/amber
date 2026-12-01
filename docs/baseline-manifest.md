# Supplied baseline — 2026-12-01
Archive AMBER_baseline.zip, seven files, 115172 bytes uncompressed. Owner supplied; installed equivalence not independently verified. Exact SHA256:
```
46494a7d16f23c1eeab1bb6885417c6208d7417013a9ee8e339cf1aa8067442d  media_auto_optimizer.py
7d8f8f90b754e642ec4cf92abcd0f4863fa63e5fd0a23dde9cc308fbfb2cf5ca  photo_storage_optimizer_service.py
a8ce43dac33578d6c77d974e669d24fdfdcec37358874899f16a5d6511b67e80  photo_storage_optimizer_v7.py
858a8c7ef4083c8ac14b58de86316328e9bf545ea6ea9584d12b08ce070c89b9  start_media_optimizer.sh
67d39e6b87489bb2dd463df60fcf451d7c816f293c1aff4e5677ef918a0a4d06  stop_media_optimizer.sh
a2013080c778aee9e972f9356ce3758154c024884132146d70d11e669c85c042  video_storage_optimizer.py
7197d1d88402531c95c9af59e94dbc22c0555c006580bf0688e67854e682b842  video_storage_optimizer_service.py
```
All five Python files passed py_compile. Both shell scripts passed bash -n (invoked separately for startup script; shutdown still needs independent check). No media tests run. Preliminary grep for private strings showed generic Android paths and Adobe namespace, not a full privacy review. Source import pending: connector accepts text, no direct container file upload established. Do not reconstruct source from summaries.
## Preliminary findings
- Startup guard checks photo v3, not v7; no common lock across manual/service processes (F07).
- Watcher treats exit zero as attempted, including possible skips; video threshold 20 MB versus manual preference 10 MB (F03/F09).
- Watcher checks charging before video only; no continuous thermal/power guard (A04/A05).
- Both engines check size/mtime before replace; replacement and ledger writes separate; crash window and same-signature mutation need tests (F08).
- Separate path-keyed photo, video and watcher tables; rename identity not preserved (F04/F05/F06).
- Stop script signals watcher PID only; child shutdown and PID reuse need verification (A08).
These are preliminary static findings, not a full audit.
