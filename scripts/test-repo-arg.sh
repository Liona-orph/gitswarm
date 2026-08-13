#!/usr/bin/env bash
set -euo pipefail

tmpdir="$(mktemp -d)"
out="$tmpdir/out.txt"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cleanup() {
  rm -rf "$tmpdir"
}
trap cleanup EXIT

git init -q "$tmpdir"

GITSWARM_ROOT="$root" python3 - "$tmpdir" "$out" <<'PY'
import os
import subprocess
import sys
import time
from pathlib import Path

repo = sys.argv[1]
out = Path(sys.argv[2])
root = Path(os.environ["GITSWARM_ROOT"])

with out.open('w') as fh:
    proc = subprocess.Popen(
        ['node', './bin/gitswarm.js', '--repo', repo, '0'],
        cwd=root,
        stdout=fh,
        stderr=subprocess.STDOUT,
        text=True,
    )
    time.sleep(1.2)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
PY

grep -F "$tmpdir/.gitswarm/state" "$out"
grep -F "$tmpdir/.agent-worktrees" "$out"
