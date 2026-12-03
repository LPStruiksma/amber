# R0 synthetic device canary — INT 011
Expanded main CI at 77c69c45ee75e2ee43202808fe4bac04d9eaf9ef, run 47114582611, verified 105/105 per Python version, no failures/errors/skips. INT approves only this synthetic scratch diagnostic, subject to owner choosing to run it. This is not permission for media inventory, replacement or production migration.

Prerequisites: normal Termux account, Python >=3.10, curl, already granted shared storage access, legacy optimizer/watcher and any child jobs stopped, no concurrent writers to new scratch or namespace. Select a fresh dedicated empty directory, not an existing album or symlink; example below fails if AMBER-scratch already exists. Do not retry by deleting existing directories. No root or escalation. Script download pinned to tested commit and Git blob verified before execution. Small script remains in private temporary directory; empty scratch remains after successful cleanup. Do not share shell errors or tracebacks; return JSON and probe_exit only. Stop on blocked/retained/nonzero/abnormal output; inspect locally, no sweeping. Root/ancestor listing may be denied on Android; report rather than bypass. Even all checks passing does not establish F05 support or C03 authority. The diagnostic creates/removes only its own tiny synthetic fixture under quiescent scratch assumptions; residual namespace races remain.

```sh
(
  umask 077
  work=$(mktemp -d "$HOME/amber-r0.XXXXXX") || exit 1
  curl -fLsS 'https://raw.githubusercontent.com/LPStruiksma/amber/77c69c45ee75e2ee43202808fe4bac04d9eaf9ef/tools/android_probe.py' -o "$work/android_probe.py" || exit 1
  python -c 'import hashlib,sys; b=open(sys.argv[1],"rb").read(); sys.exit(0 if hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()=="d163e85c39b8d3445b8b50687075b1bbaa66215c" else 1)' "$work/android_probe.py" || exit 1
  scratch=/storage/emulated/0/AMBER-scratch
  mkdir -- "$scratch" || exit 1
  python "$work/android_probe.py" --scratch "$scratch"
  rc=$?
  printf 'probe_exit=%s\n' "$rc"
  exit "$rc"
)
```

## Current approved follow-up (INT 015)
Original synthetic fixture command above is historical; do not retry it. QA audit repair merged and post-merge run 47225133034 both jobs 120/120 verified. Owner may run only the pinned read-only traversal diagnostic against existing scratch, no storage writes apart from private script download, no escalation. Both explicit modes may be tested independently even if the other blocks. Send two fixed JSON reports; no raw errors, names or tracebacks. Partial is observation, not permission to optimize real media.

```sh
(
  work=$(mktemp -d "$HOME/amber-traversal.XXXXXX") || exit 1
  curl -fsSL 'https://raw.githubusercontent.com/LPStruiksma/amber/27e9f84820fda509a14aefe8976e01fd59e8a958/tools/android_traversal.py' -o "$work/check.py" || exit 1
  python -c 'import hashlib,sys; b=open(sys.argv[1],"rb").read(); sys.exit(0 if hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()=="973e6acf13692817e97940cdc7fe4da8d149ed0e" else 1)' "$work/check.py" || exit 1
  root=/storage/emulated/0
  scratch="$root/AMBER-scratch"
  python "$work/check.py" --scratch "$scratch" --anchor "$root"
  python "$work/check.py" --scratch "$scratch" --ancestor-mode opath
)
```
