#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmprepo="$(mktemp -d)"
coldrepo="$(mktemp -d)"
tmpbin="$(mktemp -d)"
trap 'rm -rf "$tmprepo" "$coldrepo" "$tmpbin"' EXIT

git init -q "$tmprepo"
git -C "$tmprepo" remote add origin https://github.com/vukrosic/gitswarm.git
git init -q "$coldrepo"
git -C "$coldrepo" remote add origin https://github.com/vukrosic/gitswarm.git
repo_real="$(python3 - "$tmprepo" <<'PY'
import os, sys
print(os.path.realpath(sys.argv[1]))
PY
)"

cat > "$tmpbin/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
case "$1 $2" in
  "auth status")
    exit 0
    ;;
  "repo view")
    cat <<'JSON'
{"nameWithOwner":"vukrosic/gitswarm","url":"https://github.com/vukrosic/gitswarm","defaultBranchRef":{"name":"main"}}
JSON
    ;;
  "issue list")
    cat <<'JSON'
[{"number":1}]
JSON
    ;;
  "pr list")
    cat <<'JSON'
[{"number":2}]
JSON
    ;;
  "label list")
    cat <<'JSON'
[{"name":"claim-next"},{"name":"agent-friendly"}]
JSON
    ;;
  *)
    echo "unexpected gh call: $*" >&2
    exit 1
    ;;
esac
EOF
chmod +x "$tmpbin/gh"

set +e
GITSWARM_GH_BIN="$tmpbin/gh" node "$root/bin/gitswarm.js" doctor --repo "$coldrepo" >"$coldrepo/doctor.out"
cold_rc=$?
set -e
test "$cold_rc" -eq 1
test ! -e "$coldrepo/.gitswarm/state"
test ! -e "$coldrepo/.agent-worktrees"

GITSWARM_GH_BIN="$tmpbin/gh" node "$root/bin/gitswarm.js" init --repo "$tmprepo" >"$tmprepo/init.out"
test -f "$tmprepo/.gitswarm/config.json"
test -d "$tmprepo/.gitswarm/state"
test -d "$tmprepo/.agent-worktrees"

python3 - "$tmprepo/.gitswarm/config.json" "$repo_real" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
assert data["repo_root"] == sys.argv[2]
assert data["dashboard_port"] == 7777
assert data["state_dir"] == ".gitswarm/state"
assert data["worktree_dir"] == ".agent-worktrees"
PY

GITSWARM_GH_BIN="$tmpbin/gh" node "$root/bin/gitswarm.js" doctor --repo "$tmprepo" >"$tmprepo/doctor.out"
grep -F "✓ config" "$tmprepo/doctor.out"
grep -F "✓ gh auth" "$tmprepo/doctor.out"
grep -F "✓ gh repo" "$tmprepo/doctor.out"
grep -F "✓ gh issues" "$tmprepo/doctor.out"
grep -F "✓ gh prs" "$tmprepo/doctor.out"
grep -F "✓ git remote" "$tmprepo/doctor.out"
grep -F "✓ labels" "$tmprepo/doctor.out"
grep -F "✓ state dir" "$tmprepo/doctor.out"
grep -F "✓ worktree dir" "$tmprepo/doctor.out"
