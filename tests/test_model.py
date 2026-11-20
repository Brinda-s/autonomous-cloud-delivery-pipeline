import json
import shutil

import pytest

from model.evaluate import QualityGateFailed, check


def test_quality_gate_passes_for_trained_model(artifacts):
    meta = check(artifacts, min_accuracy=0.9, min_f1=0.9)
    assert meta["version"] == meta["sha256"][:12]


def test_quality_gate_blocks_underperforming_model(artifacts):
    with pytest.raises(QualityGateFailed, match="accuracy"):
        check(artifacts, min_accuracy=1.01, min_f1=0.0)


def test_quality_gate_detects_tampered_artifact(artifacts, tmp_path):
    bad = tmp_path / "bad"
    shutil.copytree(artifacts, bad)
    meta = json.loads((bad / "metadata.json").read_text())
    meta["sha256"] = "0" * 64
    (bad / "metadata.json").write_text(json.dumps(meta))
    with pytest.raises(QualityGateFailed, match="integrity"):
        check(bad, 0.0, 0.0)
