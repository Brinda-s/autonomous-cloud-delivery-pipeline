"""Train the model and emit a versioned, content-addressed artifact bundle.

Output layout (``--out``):
    model.joblib    serialized scikit-learn pipeline
    metadata.json   version, sha256, metrics, schema - the contract the
                    serving app and the delivery pipeline both rely on
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import joblib
from sklearn.datasets import load_iris
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

MODEL_NAME = "iris-classifier"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def train(out_dir: Path, seed: int = 42) -> dict:
    dataset = load_iris()
    x_train, x_test, y_train, y_test = train_test_split(
        dataset.data, dataset.target, test_size=0.25, random_state=seed, stratify=dataset.target
    )

    pipeline = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500, random_state=seed))
    pipeline.fit(x_train, y_train)
    predictions = pipeline.predict(x_test)

    metrics = {
        "accuracy": round(float(accuracy_score(y_test, predictions)), 4),
        "f1_macro": round(float(f1_score(y_test, predictions, average="macro")), 4),
        "test_samples": int(len(y_test)),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    model_path = out_dir / "model.joblib"
    joblib.dump(pipeline, model_path)
    sha = sha256_file(model_path)

    metadata = {
        "model_name": MODEL_NAME,
        "version": sha[:12],
        "sha256": sha,
        "metrics": metrics,
        "features": list(dataset.feature_names),
        "classes": [str(c) for c in dataset.target_names],
        "seed": seed,
        "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (out_dir / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("artifacts"))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    meta = train(args.out, args.seed)
    print(json.dumps({k: meta[k] for k in ("model_name", "version", "metrics")}, indent=2))


if __name__ == "__main__":
    main()
