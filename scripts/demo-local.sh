#!/usr/bin/env bash
# End-to-end pipeline demo on your laptop: three environments as local
# containers (dev :8001, staging :8002, production :8003).
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PY:-.venv/bin/python}"
export DEPLOYCTL_BACKEND=docker
export DEPLOYCTL_STORE=local:.deploy-state
export DEPLOYCTL_SMOKE_DELAY=1
dctl() { "$PY" -m deployctl "$@"; }
step() { printf '\n\033[1;35m==> %s\033[0m\n' "$*"; }

rm -rf .deploy-state
docker rm -f acdp-dev acdp-staging acdp-production >/dev/null 2>&1 || true

step "Train + quality gate"
"$PY" -m model.train --out artifacts
"$PY" -m model.evaluate --artifacts artifacts
VERSION="$("$PY" -c 'import json; print(json.load(open("artifacts/metadata.json"))["version"])')"

step "Build image v1"
docker build -q -t iris-classifier:v1 . >/dev/null

step "Deploy v1 to dev"
dctl deploy --image iris-classifier:v1 --model-version "$VERSION"

step "Promote dev -> staging"
dctl promote --from dev --to staging

step "Try to promote staging -> production WITHOUT approval (should be blocked)"
dctl promote --from staging --to production || echo "(blocked as expected)"

step "Promote staging -> production with approval"
dctl promote --from staging --to production --approval-ref "demo-approval-by-$(whoami)"

step "Build a corrupted v2 (artifact fails integrity check) and deploy it to dev"
rm -rf artifacts-corrupt && cp -r artifacts artifacts-corrupt
"$PY" - <<'EOF'
import json, pathlib
p = pathlib.Path("artifacts-corrupt/metadata.json")
m = json.loads(p.read_text()); m["sha256"] = "0" * 64; p.write_text(json.dumps(m))
EOF
docker build -q --build-arg MODEL_ARTIFACTS=artifacts-corrupt -t iris-classifier:v2-corrupt . >/dev/null
DEPLOYCTL_SMOKE_ATTEMPTS=4 dctl deploy --image iris-classifier:v2-corrupt --model-version "$VERSION" \
  || echo "(deploy failed and was automatically rolled back)"

step "dev still serves v1:"
curl -s localhost:8001/version; echo

step "Environment status"
dctl status

step "Audit log"
dctl audit show
dctl audit verify

echo
echo "Try: curl -s -X POST localhost:8003/predict -H 'content-type: application/json' -d '{\"features\":[6.7,3.0,5.2,2.3]}'"
echo "Clean up: make clean"
