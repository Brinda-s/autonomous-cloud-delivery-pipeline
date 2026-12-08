# Autonomous Cloud Delivery Pipeline

An automated CI/CD platform that **containerizes, tests, and deploys machine-learning model artifacts** across **dev → staging → production** on Azure, with **approval-gated promotions, automatic + manual rollback, and a tamper-evident audit log**.

It also covers the cases that usually break those guarantees: an audited **break-glass path** for incident hotfixes, **drift detection** for changes made outside the pipeline, and **signed audit bundles** that an auditor can verify offline, with no access to the repo or the cloud account.

**Stack:** Python · GitHub Actions · Docker · Azure (Container Apps, ACR, Blob Storage, Key Vault, Entra ID OIDC) · Bicep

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
    BG[[Break-glass hotfix<br/>incident id + on-call approval]] -.skips staging only.-> M
    I & K & M & R & BG -.every action.-> Z[(Hash-chained audit log<br/>WORM Blob storage)]
    Z --> S[Signed checkpoints<br/>Key Vault RS256]
    S --> X[Offline-verifiable<br/>audit bundle]
    DR[Hourly drift check] -.out-of-band change.-> Z
```

## What's in here

| Path | Purpose |
|---|---|
| `model/train.py` | Trains a scikit-learn classifier and writes a **content-addressed artifact bundle** (`model.joblib` + `metadata.json` with sha256, version, metrics). |
| `model/evaluate.py` | **Quality gate**: fails the pipeline on low accuracy/F1 or an artifact whose hash doesn't match its metadata. |
| `app/main.py` | FastAPI serving app: `/predict`, `/version`, `/health/live`, `/health/ready`. Refuses to become ready if the artifact fails its integrity check. |
| `Dockerfile` | Non-root image that ships the exact artifact bytes that passed the gate. |
| `deployctl/` | The delivery engine (standard library only, Python 3.9+): promotion policy, rollout + smoke test, auto-rollback, break-glass, drift detection, release registry, audit log. |
| `deployctl/signing.py` | Signs audit checkpoints with Azure Key Vault (or a local demo key). |
| `deployctl/verifier.py` | Standalone verifier shipped inside every audit bundle as `verify_audit.py`. |
| `.github/workflows/delivery.yml` | The full pipeline: test → train → gate → build → scan → push → dev → staging → production → audit. |
| `.github/workflows/rollback.yml` | One-click manual rollback for any environment, with a required reason. |
| `.github/workflows/breakglass.yml` | Incident hotfix straight to production, with its own approvers, and a tracking issue to reconcile it. |
| `.github/workflows/drift.yml` | Hourly check that every environment runs what the pipeline deployed. |
| `infra/main.bicep` | ACR, Log Analytics, Container Apps environment, one Container App per stage, WORM state storage, Key Vault signing key, RBAC. |
| `scripts/bootstrap-azure.sh` | One-time Azure + GitHub OIDC setup. |
| `scripts/demo-local.sh` | Runs every feature on your laptop with Docker: promotion, rollback, break-glass, drift, signed audit. |

## How the key features work

**Approval-gated promotions.** Two layers:
1. *GitHub Environments* — `staging` and `production` jobs declare `environment:`, so they pause until a required reviewer approves (production can also have a wait timer and branch restriction).
2. *`deployctl` policy* — independent of CI config, it refuses to: skip a stage (`dev → production`), promote anything that isn't currently healthy in the previous stage, promote to production without an approval reference, deploy mutable tags (`:latest`) instead of `@sha256:` digests, or promote an image other than the one this run built (`--expect-image`, guards against a newer run racing in).

**Rollback support.**
- *Automatic*: every rollout is followed by a smoke test (readiness → `/version` reports the expected model version → a real prediction). If it fails, `deployctl` immediately redeploys the previous healthy release and re-verifies it. A failed release is recorded and can never be promoted.
- *Manual*: `rollback.yml` (or `deployctl rollback --env production --reason "..."`) restores the previous healthy release with a different image. Repeated rollbacks walk further back in history.

**Audit logging.** Every action — deploys, promotions, rejections, failures, rollbacks — appends a record with timestamp, actor, commit, workflow run URL, and details. Records are **hash-chained** (each includes the previous record's SHA-256), so `deployctl audit verify` detects any edited, deleted, or reordered entry. In Azure the log lives in a Blob container with versioning + soft delete, and each pipeline run also archives a copy as a build artifact.

**Break-glass hotfixes.** Urgency changes *which* gate applies, never *whether* one applies. `breakglass.yml` (or `deployctl hotfix`) ships an image straight to production, skipping staging, but:
- it runs under a separate `production-breakglass` GitHub environment with its own small on-call reviewer group, and needs an incident id (`INC-1042`), a reason, and a digest-pinned image
- it is smoke-tested and auto-rolled-back like any deploy, and logged as `breakglass.invoked` in the same audit log
- the release is marked **unreviewed**. Normal promotions to production are blocked until the same image goes through dev and staging, which logs `breakglass.reconciled`. A tracking issue is opened automatically.

**Drift detection.** The gate only protects changes that go through it. `deployctl drift` compares the image each environment *actually* runs with what the release registry says was deployed. A portal edit, a direct `az containerapp update`, or a deleted app is logged once as `drift.detected` (and `drift.resolved` when it's fixed) and fails the run with exit code `5`. `drift.yml` runs it hourly, and the delivery pipeline runs it after every rollout.

**Verifiable audit export.** The hash chain catches edits, but someone with write access could truncate the log or rewrite the whole chain. So:
- **Signed checkpoints.** After each pipeline run, the chain head is signed with an RSA key in **Azure Key Vault**. The pipeline identity can call *sign* but can't export the key, so a forged or rewritten history won't match any signature. Truncation below a checkpoint is detected too.
- **WORM storage.** The state storage account uses version-level immutability: every version of the log is kept for `auditRetentionDays` (default 400) and can't be edited or deleted. Set `lockAuditRetention=true` to make the policy irreversible.
- **Offline bundles.** `deployctl audit bundle` writes a zip with the log, the signed checkpoints, the public key, a manifest of file hashes, and `verify_audit.py`, a short standard-library verifier. Each pipeline run uploads one as a build artifact.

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

The demo runs three environments as local containers: dev (`:8001`), staging (`:8002`) and production (`:8003`). In order, it:
1. promotes v1 through all three, with production **blocking** a promotion that has no approval
2. deploys a build with a corrupted model and shows the smoke test fail and **auto-rollback** restore v1
3. ships a **break-glass hotfix** for `INC-1042`, shows a normal release being blocked from overwriting it, then **reconciles** it through staging
4. swaps the staging container by hand and shows **drift detection** catch it
5. signs a checkpoint, exports an **audit bundle**, verifies it offline with the pinned key fingerprint, then deletes records from the bundle and shows verification **fail**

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

## Verifying an audit bundle (for auditors and buyers)

No repo, cloud, or package installs needed: just Python 3.9+.

1. Get the bundle zip from the system owner (it's a build artifact of each pipeline run).
2. Get the **signing key fingerprint** through a separate channel you trust, for example the owner's security page or a signed email. Don't take it from the bundle, since a forger would ship their own key.
3. Unzip the bundle and run:
   ```bash
   python3 verify_audit.py audit-bundle.zip --expect-key-fingerprint SHA256:<fingerprint>
   ```

`RESULT: VERIFIED` means the history is complete up to the last signed checkpoint and hasn't been altered. The verifier is about 200 lines with no dependencies, so it's practical to read before trusting it.

## deployctl reference

```
deployctl [--backend noop|docker|azure] [--store local:<dir>|azblob://<acct>/<container>]
          [--signer local:<keyfile>|azkv://<vault>/<key>] <command>

  deploy   --image IMG --model-version V           new build -> dev
  promote  --from ENV --to ENV [--approval-ref R] [--expect-image IMG]
  rollback --env ENV --reason TEXT
  hotfix   --image IMG --model-version V --incident INC-123 --reason TEXT --approval-ref R
  drift    [--json]
  status   [--json]
  audit    show|export|verify|checkpoint|fingerprint
  audit    bundle [--out audit-bundle.zip]
  keygen   --out KEYFILE [--bits 3072]              local demo key only
  smoke    --url URL [--expect-model-version V]
```

Exit codes: `0` ok · `1` error · `2` audit log tampered · `3` policy violation · `4` deployment failed (after rollback attempt) · `5` drift detected.

## Talking points (for interviews)

- **Why digests, not tags?** Tags are mutable. Pinning `name@sha256:…` guarantees production runs the exact bytes that passed dev and staging.
- **Why two approval layers?** GitHub Environment rules can be misconfigured or bypassed by editing the workflow; `deployctl` enforces promotion order and approval in code, and records *who* approved via the run URL.
- **Why hash-chain the audit log?** An append-only file can still be edited. Chaining makes tampering detectable, and Blob versioning keeps every prior copy.
- **Why integrity-check the model in the container?** A corrupt or swapped artifact never reports ready, so it can't pass the smoke test, so it's rolled back automatically — demonstrated in `make demo`.
- **Doesn't break-glass defeat the gates?** It swaps the reviewer group, not the controls: the hotfix is still approved, smoke-tested, rolled back on failure, and logged, and it blocks normal releases until it has been through staging.
- **Why drift detection?** Gates only cover changes that go through the pipeline. Drift detection is the control for everything that doesn't.
- **Why sign checkpoints if the log is already hash-chained?** A hash chain proves internal consistency, not authenticity: anyone who can write the log can recompute every hash. A signature from a key they can't use (Key Vault) pins the real history, and also catches truncation.
- **Why ship the verifier inside the bundle?** Auditors shouldn't need your repo, cloud account, or toolchain. A dependency-free script they can read, plus a key fingerprint they get out of band, is enough.
- **Concurrency:** rollouts share a GitHub `concurrency` group, so two pipelines never mutate an environment at once; `--expect-image` covers the remaining race where a newer build lands in dev before an older run's approval.
