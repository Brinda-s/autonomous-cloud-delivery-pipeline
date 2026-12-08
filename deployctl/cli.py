"""deployctl command line.

Configuration comes from flags or environment variables:
  DEPLOYCTL_BACKEND  noop | docker | azure                        (default: noop)
  DEPLOYCTL_STORE    local:<dir> | azblob://<acct>/<container>    (default: local:.deploy-state)
  DEPLOYCTL_SIGNER   local:<keyfile> | azkv://<vault>/<key>       (optional; signs audit checkpoints)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from deployctl import ENVIRONMENTS
from deployctl.audit import AuditLog
from deployctl.backends import BackendError, backend_from_name
from deployctl.bundle import export_bundle
from deployctl.pipeline import DRIFT, DeliveryPipeline, DeploymentFailed
from deployctl.policy import PolicyViolation
from deployctl.registry import ReleaseRegistry
from deployctl.signing import LocalSigner, SigningError, signer_from_uri
from deployctl.smoke import SmokeTestFailed, smoke_test
from deployctl.store import StoreError, store_from_uri

EXIT_ERROR, EXIT_TAMPERED, EXIT_POLICY, EXIT_DEPLOY_FAILED, EXIT_DRIFT = 1, 2, 3, 4, 5


def _gh_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            for key, value in values.items():
                fh.write(f"{key}={value}\n")


def _gh_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(markdown + "\n")


def _report(action: str, env: str, release) -> None:
    flag = "" if release.reviewed else f" [UNREVIEWED break-glass {release.incident}]"
    print(f"{action}: {env} now runs {release.image} (model {release.model_version}, release {release.id}){flag}")
    _gh_output(image=release.image, model_version=release.model_version, release_id=release.id)
    _gh_summary(
        f"### {action} -> `{env}`{flag}\n\n| image | model | release | approval |\n|---|---|---|---|\n"
        f"| `{release.image}` | `{release.model_version}` | `{release.id}` | {release.approval_ref or '-'} |"
    )


def _signer(args, required: bool = False):
    signer = signer_from_uri(args.signer)
    if required and signer is None:
        raise ValueError("no signer configured: pass --signer or set DEPLOYCTL_SIGNER")
    return signer


def cmd_deploy(args, pipeline: DeliveryPipeline) -> None:
    _report("Deployed", "dev", pipeline.deploy_build(args.image, args.model_version))


def cmd_promote(args, pipeline: DeliveryPipeline) -> None:
    release = pipeline.promote(args.source, args.target, args.approval_ref, args.expect_image)
    _report("Promoted", args.target, release)


def cmd_rollback(args, pipeline: DeliveryPipeline) -> None:
    _report("Rolled back", args.env, pipeline.rollback(args.env, args.reason))


def cmd_hotfix(args, pipeline: DeliveryPipeline) -> None:
    release = pipeline.hotfix(args.image, args.model_version, args.incident, args.reason, args.approval_ref)
    _report("BREAK-GLASS hotfix", "production", release)
    print("Reconcile it: deploy the same image to dev and promote it through staging to production.")


def cmd_drift(args, pipeline: DeliveryPipeline) -> None:
    results = pipeline.detect_drift()
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            line = f"{r['environment']:<11} {r['status'].upper():<13}"
            if r["status"] == DRIFT:
                line += f" expected {r['expected'] or '(nothing)'}, actually running {r['actual'] or '(nothing)'}"
            elif r["expected"]:
                line += f" {r['expected']}"
            print(line)
    drifted = [r["environment"] for r in results if r["status"] == DRIFT]
    if drifted:
        _gh_summary(f"### Drift detected in: {', '.join(drifted)}")
        sys.exit(EXIT_DRIFT)


def cmd_status(args, pipeline: DeliveryPipeline) -> None:
    registry: ReleaseRegistry = pipeline.registry
    rows = []
    for env in ENVIRONMENTS:
        cur = registry.current(env)
        previous = registry.previous_healthy(env)
        rows.append({
            "environment": env,
            "image": cur.image if cur else None,
            "model_version": cur.model_version if cur else None,
            "deployed_at": cur.deployed_at if cur else None,
            "source": cur.source if cur else None,
            "reviewed": cur.reviewed if cur else None,
            "incident": cur.incident if cur else None,
            "rollback_target": previous.image if previous else None,
        })
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    for row in rows:
        print(f"{row['environment']:<11} {row['model_version'] or '-':<14} {row['image'] or '(nothing deployed)'}")
        if row["deployed_at"]:
            print(f"{'':<11} deployed {row['deployed_at']} via {row['source']}; "
                  f"rollback target: {row['rollback_target'] or 'none'}")
        if row["reviewed"] is False:
            print(f"{'':<11} !! UNREVIEWED break-glass hotfix ({row['incident']}): promote it through staging")


def cmd_audit(args, pipeline: DeliveryPipeline) -> None:
    log: AuditLog = pipeline.audit
    if args.audit_cmd == "verify":
        signer = _signer(args)
        problems, notes = log.verify_detailed(signer.public_jwk() if signer else None)
        for note in notes:
            print(f"  - {note}")
        if problems:
            for p in problems:
                print(f"TAMPERED: {p}", file=sys.stderr)
            sys.exit(EXIT_TAMPERED)
        print(f"Audit log intact: {len(log.entries())} records, hash chain"
              f"{' and signatures' if signer else ''} verified.")
        return
    if args.audit_cmd == "checkpoint":
        cp = log.checkpoint(_signer(args, required=True))
        print(f"Signed checkpoint at record {cp['seq']} with key {cp['key_id']}")
        return
    if args.audit_cmd == "bundle":
        signer = _signer(args)
        out = Path(args.out)
        manifest = export_bundle(log, signer, out)
        print(f"Wrote {out}: {manifest['records']} records, {manifest['checkpoints']} checkpoint(s), "
              f"key {manifest['key_fingerprint']}")
        _gh_output(bundle=str(out), key_fingerprint=manifest["key_fingerprint"])
        return
    if args.audit_cmd == "fingerprint":
        print(_signer(args, required=True).fingerprint())
        return
    entries = log.entries()[-args.limit:] if args.limit else log.entries()
    if args.audit_cmd == "export":
        for entry in entries:
            print(json.dumps(entry, sort_keys=True))
        return
    for e in entries:
        d = e["details"]
        target = d.get("environment") or d.get("target") or ""
        what = (d.get("image") or d.get("to_image") or d.get("actual_image") or d.get("reason") or "")
        if d.get("incident"):
            what = f"[{d['incident']}] {what}"
        print(f"#{e['seq']:<4} {e['timestamp']}  {e['event']:<20} {target:<11} {e['context']['actor']:<12} {what}")


def cmd_keygen(args) -> None:
    signer = LocalSigner.generate(args.out, args.bits)
    print(f"Wrote {args.out} (keep it private). Fingerprint: {signer.fingerprint()}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deployctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", default=os.environ.get("DEPLOYCTL_BACKEND", "noop"))
    parser.add_argument("--store", default=os.environ.get("DEPLOYCTL_STORE", "local:.deploy-state"))
    parser.add_argument("--signer", default=os.environ.get("DEPLOYCTL_SIGNER"))
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("deploy", help="deploy a freshly built image to dev")
    p.add_argument("--image", required=True)
    p.add_argument("--model-version", required=True)
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("promote", help="promote the live release of one environment to the next")
    p.add_argument("--from", dest="source", required=True, choices=ENVIRONMENTS)
    p.add_argument("--to", dest="target", required=True, choices=ENVIRONMENTS)
    p.add_argument("--approval-ref", help="link/ID of the approval (required for production)")
    p.add_argument("--expect-image", help="refuse unless the source env runs exactly this image")
    p.set_defaults(func=cmd_promote)

    p = sub.add_parser("rollback", help="restore the previous healthy release")
    p.add_argument("--env", required=True, choices=ENVIRONMENTS)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("hotfix", help="break-glass: ship straight to production for an incident")
    p.add_argument("--image", required=True)
    p.add_argument("--model-version", required=True)
    p.add_argument("--incident", required=True, help="incident id, e.g. INC-1042")
    p.add_argument("--reason", required=True)
    p.add_argument("--approval-ref", help="approval from the break-glass approvers (required)")
    p.set_defaults(func=cmd_hotfix)

    p = sub.add_parser("drift", help="compare what is running with what was deployed")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_drift)

    p = sub.add_parser("status", help="show what is live in each environment")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("audit", help="inspect, sign, verify or export the audit log")
    p.add_argument("audit_cmd", choices=["show", "verify", "export", "checkpoint", "bundle", "fingerprint"])
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--out", default="audit-bundle.zip", help="bundle path (audit bundle)")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("keygen", help="create a local signing key (demo use only)")
    p.add_argument("--out", required=True)
    p.add_argument("--bits", type=int, default=3072)
    p.set_defaults(func=None)

    p = sub.add_parser("smoke", help="run the smoke test against a URL")
    p.add_argument("--url", required=True)
    p.add_argument("--expect-model-version")
    p.set_defaults(func=None)
    return parser


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "smoke":
            version = smoke_test(args.url, args.expect_model_version)
            print(f"Smoke test passed: {json.dumps(version)}")
            return
        if args.command == "keygen":
            cmd_keygen(args)
            return
        pipeline = DeliveryPipeline(backend_from_name(args.backend), store_from_uri(args.store))
        args.func(args, pipeline)
    except PolicyViolation as exc:
        print(f"POLICY VIOLATION: {exc}", file=sys.stderr)
        sys.exit(EXIT_POLICY)
    except DeploymentFailed as exc:
        print(f"DEPLOYMENT FAILED: {exc}", file=sys.stderr)
        sys.exit(EXIT_DEPLOY_FAILED)
    except (SmokeTestFailed, BackendError, StoreError, SigningError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(EXIT_ERROR)


if __name__ == "__main__":
    main()
