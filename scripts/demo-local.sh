#!/usr/bin/env bash
# End-to-end pipeline demo on your laptop: three environments as local
# containers (dev :8001, staging :8002, production :8003).
#
#   1. promote dev -> staging -> production with approval gates
#   2. automatic rollback of a corrupted release
#   3. break-glass hotfix, blocked promotion, reconciliation through staging
#   4. drift detection of an out-of-band change
#   5. signed audit checkpoints + an offline-verifiable bundle, and tamper detection
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PY:-.venv/bin/python}"
export DEPLOYCTL_BACKEND=docker
export DEPLOYCTL_STORE=local:.deploy-state
export DEPLOYCTL_SIGNER=local:.deploy-keys/audit-signing.json
export DEPLOYCTL_SMOKE_DELAY=1
dctl() { "$PY" -m deployctl "$@"; }
step() { printf '\n\033[1;35m==> %s\033[0m\n' "$*"; }
expect_fail() { if "$@"; then echo "!! expected this to fail"; exit 1; else echo "(blocked as expected)"; fi; }

rm -rf .deploy-state
docker rm -f acdp-dev acdp-staging acdp-production >/dev/null 2>&1 || true
[ -f .deploy-keys/audit-signing.json ] || dctl keygen --out .deploy-keys/audit-signing.json --bits 2048

step "Train + quality gate"
"$PY" -m model.train --out artifacts
"$PY" -m model.evaluate --artifacts artifacts
VERSION="$("$PY" -c 'import json; print(json.load(open("artifacts/metadata.json"))["version"])')"

step "Build images: v1, a v1 hotfix, and a v2 with a corrupted model"
docker build -q -t iris-classifier:v1 . >/dev/null
docker build -q --build-arg APP_VERSION=hotfix-1 -t iris-classifier:v1-hotfix . >/dev/null
rm -rf artifacts-corrupt && cp -r artifacts artifacts-corrupt
"$PY" - <<'EOF'
import json, pathlib
p = pathlib.Path("artifacts-corrupt/metadata.json")
m = json.loads(p.read_text()); m["sha256"] = "0" * 64; p.write_text(json.dumps(m))
EOF
docker build -q --build-arg MODEL_ARTIFACTS=artifacts-corrupt -t iris-classifier:v2-corrupt . >/dev/null

# ---- 1. gated promotion --------------------------------------------------------
step "Deploy v1 to dev, promote to staging"
dctl deploy --image iris-classifier:v1 --model-version "$VERSION"
dctl promote --from dev --to staging

step "Promote to production WITHOUT approval"
expect_fail dctl promote --from staging --to production

step "Promote to production with approval"
dctl promote --from staging --to production --approval-ref "demo-approval-by-$(whoami)"

# ---- 2. automatic rollback -------------------------------------------------------
step "Deploy the corrupted v2 to dev (fails its smoke test -> automatic rollback)"
DEPLOYCTL_SMOKE_ATTEMPTS=4 expect_fail dctl deploy --image iris-classifier:v2-corrupt --model-version "$VERSION"
echo "dev serves: $(curl -s localhost:8001/version)"

# ---- 3. break-glass ----------------------------------------------------------------
step "Break-glass without an incident id"
expect_fail dctl hotfix --image iris-classifier:v1-hotfix --model-version "$VERSION" \
  --incident urgent --reason "prod is down" --approval-ref oncall-ok

step "Break-glass hotfix straight to production for INC-1042"
dctl hotfix --image iris-classifier:v1-hotfix --model-version "$VERSION" \
  --incident INC-1042 --reason "scores out of range for new customers" --approval-ref "oncall-approval-by-$(whoami)"
echo "production serves app_version: $(curl -s localhost:8003/version | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["app_version"])')"

step "A normal release can't overwrite the unreviewed hotfix"
expect_fail dctl promote --from staging --to production --approval-ref release-42

step "Reconcile: send the hotfix image through dev and staging"
dctl deploy --image iris-classifier:v1-hotfix --model-version "$VERSION"
dctl promote --from dev --to staging
dctl promote --from staging --to production --approval-ref "reconcile-INC-1042"

# ---- 4. drift ----------------------------------------------------------------------
step "Someone swaps the staging container by hand, behind the pipeline's back"
docker rm -f acdp-staging >/dev/null
docker run -d --name acdp-staging -p 8002:8000 iris-classifier:v1 >/dev/null
expect_fail dctl drift

step "Put it back and re-check"
docker rm -f acdp-staging >/dev/null
docker run -d --name acdp-staging -p 8002:8000 iris-classifier:v1-hotfix >/dev/null
dctl drift

# ---- 5. signed, verifiable audit -------------------------------------------------------
step "Environment status and audit log"
dctl status
dctl audit show

step "Sign a checkpoint, export a bundle, verify it offline with the pinned key"
dctl audit checkpoint
dctl audit bundle --out audit-bundle-demo.zip
FINGERPRINT="$(dctl audit fingerprint)"
rm -rf .deploy-state/auditor && mkdir -p .deploy-state/auditor
(cd .deploy-state/auditor && unzip -q ../../audit-bundle-demo.zip && python3 -I verify_audit.py . --expect-key-fingerprint "$FINGERPRINT")

step "Tamper: delete the last 3 records (the hash chain alone would still look valid)"
"$PY" - <<'EOF'
import json, pathlib
p = pathlib.Path(".deploy-state/auditor/audit.jsonl")
rows = [json.loads(l) for l in p.read_text().splitlines()][:-3]
p.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
EOF
(cd .deploy-state/auditor && expect_fail python3 -I verify_audit.py . --expect-key-fingerprint "$FINGERPRINT")

echo
echo "Clean up: make clean"
