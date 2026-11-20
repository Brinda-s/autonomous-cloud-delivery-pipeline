"""Model quality gate: blocks the pipeline if an artifact is corrupt or underperforms."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from model.train import sha256_file


class QualityGateFailed(Exception):
    pass


def check(artifacts: Path, min_accuracy: float, min_f1: float) -> dict:
    meta_path = artifacts / "metadata.json"
    model_path = artifacts / "model.joblib"
    if not meta_path.exists() or not model_path.exists():
        raise QualityGateFailed(f"artifact bundle incomplete in {artifacts}")

    meta = json.loads(meta_path.read_text())
    actual_sha = sha256_file(model_path)
    if actual_sha != meta["sha256"]:
        raise QualityGateFailed(f"integrity check failed: sha256 {actual_sha} != metadata {meta['sha256']}")

    failures = []
    if meta["metrics"]["accuracy"] < min_accuracy:
        failures.append(f"accuracy {meta['metrics']['accuracy']} < {min_accuracy}")
    if meta["metrics"]["f1_macro"] < min_f1:
        failures.append(f"f1_macro {meta['metrics']['f1_macro']} < {min_f1}")
    if failures:
        raise QualityGateFailed("; ".join(failures))
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    parser.add_argument("--min-accuracy", type=float, default=0.90)
    parser.add_argument("--min-f1", type=float, default=0.90)
    args = parser.parse_args()
    try:
        meta = check(args.artifacts, args.min_accuracy, args.min_f1)
    except QualityGateFailed as exc:
        print(f"QUALITY GATE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Quality gate passed for {meta['model_name']}@{meta['version']}: {meta['metrics']}")


if __name__ == "__main__":
    main()
