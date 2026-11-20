"""deployctl command line.

Configuration comes from flags or environment variables:
  DEPLOYCTL_BACKEND  noop | docker | azure          (default: noop)
  DEPLOYCTL_STORE    local:<dir> | azblob://<acct>/<container>  (default: local:.deploy-state)
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from deployctl import ENVIRONMENTS
from deployctl.audit import AuditLog
from deployctl.backends import BackendError, backend_from_name
from deployctl.pipeline import DeliveryPipeline, DeploymentFailed
from deployctl.policy import PolicyViolation
from deployctl.registry import ReleaseRegistry
from deployctl.smoke import SmokeTestFailed, smoke_test
from deployctl.store import StoreError, store_from_uri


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
    print(f"{action}: {env} now runs {release.image} (model {release.model_version}, release {release.id})")
    _gh_output(image=release.image, model_version=release.model_version, release_id=release.id)
    _gh_summary(
        f"### {action} -> `{env}`\n\n| image | model | release | approval |\n|---|---|---|---|\n"
        f"| `{release.image}` | `{release.model_version}` | `{release.id}` | {release.approval_ref or '-'} |"
    )


def cmd_deploy(args, pipeline: DeliveryPipeline) -> None:
    _report("Deployed", "dev", pipeline.deploy_build(args.image, args.model_version))


def cmd_promote(args, pipeline: DeliveryPipeline) -> None:
    release = pipeline.promote(args.source, args.target, args.approval_ref, args.expect_image)
    _report("Promoted", args.target, release)


def cmd_rollback(args, pipeline: DeliveryPipeline) -> None:
    _report("Rolled back", args.env, pipeline.rollback(args.env, args.reason))


def cmd_status(args, pipeline: DeliveryPipeline) -> None:
    registry: ReleaseRegistry = pipeline.registry
    rows = []
    for env in ENVIRONMENTS:
        cur = registry.current(env)
        rows.append({
            "environment": env,
            "image": cur.image if cur else None,
            "model_version": cur.model_version if cur else None,
            "deployed_at": cur.deployed_at if cur else None,
            "source": cur.source if cur else None,
            "rollback_target": (registry.previous_healthy(env).image if registry.previous_healthy(env) else None),
        })
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    for row in rows:
        print(f"{row['environment']:<11} {row['model_version'] or '-':<14} {row['image'] or '(nothing deployed)'}")
        if row["deployed_at"]:
            print(f"{'':<11} deployed {row['deployed_at']} via {row['source']}; "
                  f"rollback target: {row['rollback_target'] or 'none'}")


def cmd_audit(args, pipeline: DeliveryPipeline) -> None:
    log: AuditLog = pipeline.audit
    if args.audit_cmd == "verify":
        problems = log.verify()
        count = len(log.entries())
        if problems:
            for p in problems:
                print(f"TAMPERED: {p}", file=sys.stderr)
            sys.exit(2)
        print(f"Audit log intact: {count} records, hash chain verified.")
        return
    entries = log.entries()[-args.limit:] if args.limit else log.entries()
    if args.audit_cmd == "export":
        for entry in entries:
            print(json.dumps(entry, sort_keys=True))
        return
    for e in entries:
        d = e["details"]
        target = d.get("environment") or d.get("target") or ""
        what = d.get("image") or d.get("to_image") or d.get("reason") or ""
        print(f"#{e['seq']:<4} {e['timestamp']}  {e['event']:<20} {target:<11} {e['context']['actor']:<12} {what}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deployctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", default=os.environ.get("DEPLOYCTL_BACKEND", "noop"))
    parser.add_argument("--store", default=os.environ.get("DEPLOYCTL_STORE", "local:.deploy-state"))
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

    p = sub.add_parser("status", help="show what is live in each environment")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("audit", help="inspect the audit log")
    p.add_argument("audit_cmd", choices=["show", "verify", "export"])
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(func=cmd_audit)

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
        pipeline = DeliveryPipeline(backend_from_name(args.backend), store_from_uri(args.store))
        args.func(args, pipeline)
    except PolicyViolation as exc:
        print(f"POLICY VIOLATION: {exc}", file=sys.stderr)
        sys.exit(3)
    except DeploymentFailed as exc:
        print(f"DEPLOYMENT FAILED: {exc}", file=sys.stderr)
        sys.exit(4)
    except (SmokeTestFailed, BackendError, StoreError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
