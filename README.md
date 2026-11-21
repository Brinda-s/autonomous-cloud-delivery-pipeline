# Autonomous Cloud Delivery Pipeline

An automated CI/CD platform that **containerizes, tests, and deploys machine-learning model artifacts** across **dev → staging → production** on Azure, with **approval-gated promotions, automatic + manual rollback, and a tamper-evident audit log**.

**Stack:** Python · GitHub Actions · Docker · Azure (Container Apps, ACR, Blob Storage, Entra ID OIDC) · Bicep

```mermaid
flowchart LR
    A[push to main] --> B[Lint + unit tests]
    B --> C[Train model]
    C --> D{Quality gate<br/>accuracy / F1 / sha256}
    D -->|pass| E[Docker build]
    E --> F[Container smoke test]
    F --> G[Trivy CVE scan]
    G --> H[Push to ACR<br/>pinned by digest]
    H --> I[Deploy dev]
    I --> J{{Approval}}
    J --> K[Promote staging]
    K --> L{{Approval}}
    L --> M[Promote production]
    I & K & M -.smoke test fails.-> R[Auto-rollback to<br/>previous healthy release]
    I & K & M & R -.every action.-> Z[(Hash-chained<br/>audit log in Blob)]
```

## What's in here

| Path | Purpose |
|---|---|
| `model/train.py` | Trains a scikit-learn classifier and writes a **content-addressed artifact bundle** (`model.joblib` + `metadata.json` with sha256, version, metrics). |
| `model/evaluate.py` | **Quality gate**: fails the pipeline on low accuracy/F1 or an artifact whose hash doesn't match its metadata. |
| `app/main.py` | FastAPI serving app: `/predict`, `/version`, `/health/live`, `/health/ready`. Refuses to become ready if the artifact fails its integrity check. |
| `Dockerfile` | Non-root image that ships the exact artifact bytes that passed the gate. |
| `deployctl/` | The delivery engine (pure stdlib, runs in any CI step): promotion policy, rollout + smoke test, auto-rollback, release registry, audit log. |
| `.github/workflows/delivery.yml` | The full pipeline: test → train → gate → build → scan → push → dev → staging → production → audit. |
| `.github/workflows/rollback.yml` | One-click manual rollback for any environment, with a required reason. |
| `infra/main.bicep` | ACR, Log Analytics, Container Apps environment, one Container App per stage, state storage, RBAC. |
| `scripts/bootstrap-azure.sh` | One-time Azure + GitHub OIDC setup. |
| `scripts/demo-local.sh` | Runs the whole promotion/rollback flow on your laptop with Docker. |

## How the key features work

**Approval-gated promotions.** Two layers:
1. *GitHub Environments* — `staging` and `production` jobs declare `environment:`, so they pause until a required reviewer approves (production can also have a wait timer and branch restriction).
2. *`deployctl` policy* — independent of CI config, it refuses to: skip a stage (`dev → production`), promote anything that isn't currently healthy in the previous stage, promote to production without an approval reference, deploy mutable tags (`:latest`) instead of `@sha256:` digests, or promote an image other than the one this run built (`--expect-image`, guards against a newer run racing in).

**Rollback support.**
- *Automatic*: every rollout is followed by a smoke test (readiness → `/version` reports the expected model version → a real prediction). If it fails, `deployctl` immediately redeploys the previous healthy release and re-verifies it. A failed release is recorded and can never be promoted.
- *Manual*: `rollback.yml` (or `deployctl rollback --env production --reason "..."`) restores the previous healthy release with a different image. Repeated rollbacks walk further back in history.

**Audit logging.** Every action — deploys, promotions, rejections, failures, rollbacks — appends a record with timestamp, actor, commit, workflow run URL, and details. Records are **hash-chained** (each includes the previous record's SHA-256), so `deployctl audit verify` detects any edited, deleted, or reordered entry. In Azure the log lives in a Blob container with versioning + soft delete, and each pipeline run also archives a copy as a build artifact.

**No stored cloud credentials.** GitHub Actions authenticates to Azure via OIDC federation; the storage account disables shared-key auth entirely.

## Run it locally (no Azure needed)

Requires Python 3.11+ (`brew install python@3.11`) and Docker.

```bash
make install
```

```bash
make test
```

```bash
make demo
```

The demo trains a model, builds an image, deploys it to dev (`:8001`), promotes to staging (`:8002`), shows production (`:8003`) **blocking** a promotion without approval, then approves it. It then builds an image with a corrupted model artifact, deploys it, and you watch the smoke test fail and **auto-rollback** restore v1 — then prints environment status and the verified audit log.

Other commands:

```bash
.venv/bin/python -m deployctl --backend docker status
```

```bash
.venv/bin/python -m deployctl audit show
```

```bash
make clean
```

## Deploy to Azure

1. Create a GitHub repo and push this project.
2. Log in with `az login`, then run the bootstrap (creates the OIDC identity, infra, and a bootstrap image):
   ```bash
   RESOURCE_GROUP=acdp-rg LOCATION=eastus GITHUB_REPO=<owner>/<repo> ./scripts/bootstrap-azure.sh
   ```
3. Set the secrets/variables it prints (it can do this for you with `gh`).
4. In **Settings → Environments**, add required reviewers to `staging` and `production`.
5. Push to `main`. Approve the staging and production gates in the Actions UI.

Cost note: dev and staging scale to zero; production keeps one replica. Delete the resource group when done: `az group delete -n acdp-rg`.

## deployctl reference

```
deployctl [--backend noop|docker|azure] [--store local:<dir>|azblob://<acct>/<container>] <command>

  deploy   --image IMG --model-version V           new build -> dev
  promote  --from ENV --to ENV [--approval-ref R] [--expect-image IMG]
  rollback --env ENV --reason TEXT
  status   [--json]
  audit    show|verify|export
  smoke    --url URL [--expect-model-version V]
```

Exit codes: `0` ok · `1` error · `3` policy violation · `4` deployment failed (after rollback attempt).

## Talking points (for interviews)

- **Why digests, not tags?** Tags are mutable. Pinning `name@sha256:…` guarantees production runs the exact bytes that passed dev and staging.
- **Why two approval layers?** GitHub Environment rules can be misconfigured or bypassed by editing the workflow; `deployctl` enforces promotion order and approval in code, and records *who* approved via the run URL.
- **Why hash-chain the audit log?** An append-only file can still be edited. Chaining makes tampering detectable, and Blob versioning keeps every prior copy.
- **Why integrity-check the model in the container?** A corrupt or swapped artifact never reports ready, so it can't pass the smoke test, so it's rolled back automatically — demonstrated in `make demo`.
- **Concurrency:** rollouts share a GitHub `concurrency` group, so two pipelines never mutate an environment at once; `--expect-image` covers the remaining race where a newer build lands in dev before an older run's approval.
