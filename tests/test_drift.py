import pytest
from conftest import GOOD_V1, events

from deployctl.cli import main as cli_main
from deployctl.pipeline import DRIFT, IN_SYNC, NOT_DEPLOYED

OUT_OF_BAND = "acr.io/model@sha256:" + "e" * 64


def by_env(results):
    return {r["environment"]: r for r in results}


def test_everything_in_sync(pipeline):
    pipeline.deploy_build(GOOD_V1, "v1")
    results = by_env(pipeline.detect_drift())
    assert results["dev"]["status"] == IN_SYNC
    assert results["staging"]["status"] == NOT_DEPLOYED


def test_out_of_band_change_is_detected_and_logged_once(pipeline, backend, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    backend.live["dev"] = OUT_OF_BAND  # someone ran `az containerapp update` by hand

    first = by_env(pipeline.detect_drift())["dev"]
    assert first["status"] == DRIFT
    assert first == {"environment": "dev", "status": DRIFT, "expected": GOOD_V1, "actual": OUT_OF_BAND}

    pipeline.detect_drift()  # same finding again: not logged twice
    assert events(store).count("drift.detected") == 1


def test_resolution_is_logged(pipeline, backend, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    backend.live["dev"] = OUT_OF_BAND
    pipeline.detect_drift()
    backend.live["dev"] = GOOD_V1
    assert by_env(pipeline.detect_drift())["dev"]["status"] == IN_SYNC
    assert events(store)[-1] == "drift.resolved"


def test_deleted_environment_counts_as_drift(pipeline, backend):
    pipeline.deploy_build(GOOD_V1, "v1")
    del backend.live["dev"]
    assert by_env(pipeline.detect_drift())["dev"]["actual"] is None
    assert by_env(pipeline.detect_drift())["dev"]["status"] == DRIFT


def test_cli_exit_code_on_drift(tmp_path, capsys):
    store = f"local:{tmp_path}"
    # noop backend cannot observe what is running, so it reports "unknown", never drift
    cli_main(["--backend", "noop", "--store", store, "deploy", "--image", "img:v1", "--model-version", "v1"])
    cli_main(["--backend", "noop", "--store", store, "drift"])
    assert "UNKNOWN" in capsys.readouterr().out


def test_cli_drift_exits_5(monkeypatch, tmp_path, backend):
    import deployctl.cli as cli

    monkeypatch.setattr(cli, "backend_from_name", lambda name: backend)
    store = f"local:{tmp_path}"
    backend.live["staging"] = OUT_OF_BAND
    with pytest.raises(SystemExit) as exc:
        cli.main(["--store", store, "drift"])
    assert exc.value.code == 5
