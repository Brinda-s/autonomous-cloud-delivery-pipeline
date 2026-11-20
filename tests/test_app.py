import json
import shutil

from fastapi.testclient import TestClient

from app.main import create_app


def test_serves_predictions(artifacts):
    with TestClient(create_app(str(artifacts))) as client:
        assert client.get("/health/ready").status_code == 200
        version = client.get("/version").json()
        resp = client.post("/predict", json={"features": [5.1, 3.5, 1.4, 0.2]})
        assert resp.status_code == 200
        assert resp.json()["prediction"] == "setosa"
        assert resp.json()["model_version"] == version["model_version"]


def test_rejects_malformed_input(artifacts):
    with TestClient(create_app(str(artifacts))) as client:
        assert client.post("/predict", json={"features": [1.0, 2.0]}).status_code == 422


def test_tampered_artifact_is_never_ready(artifacts, tmp_path):
    bad = tmp_path / "bad"
    shutil.copytree(artifacts, bad)
    meta = json.loads((bad / "metadata.json").read_text())
    meta["sha256"] = "f" * 64
    (bad / "metadata.json").write_text(json.dumps(meta))

    with TestClient(create_app(str(bad))) as client:
        assert client.get("/health/live").status_code == 200
        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert "integrity" in ready.json()["error"]
        assert client.post("/predict", json={"features": [5.1, 3.5, 1.4, 0.2]}).status_code == 503
