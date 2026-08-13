#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cat >"$TMP/fake-gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ "$1 $2" == "label list" ]]; then
  printf '%s\n' '[{"name":"claim-next","color":"3fb950","description":"ready"},{"name":"agent-friendly","color":"1f6feb","description":"agent"}]'
  exit 0
fi
if [[ "$1 $2" == "label create" ]]; then
  printf 'created %s\n' "$3"
  exit 0
fi
echo "unexpected fake gh invocation: $*" >&2
exit 1
EOF
chmod +x "$TMP/fake-gh"

output="$(GITSWARM_GH_BIN="$TMP/fake-gh" node "$ROOT/bin/gitswarm.js" labels --repo "$ROOT")"
grep -q 'claim-next.*exists' <<<"$output"
grep -q 'in-progress.*MISSING' <<<"$output"

sync_output="$(GITSWARM_GH_BIN="$TMP/fake-gh" node "$ROOT/bin/gitswarm.js" labels --repo "$ROOT" --sync)"
grep -q 'creating in-progress' <<<"$sync_output"
grep -q 'done. 3 labels added, 2 already existed.' <<<"$sync_output"

echo "label manager smoke test: PASS"
