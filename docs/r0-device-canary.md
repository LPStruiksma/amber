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
