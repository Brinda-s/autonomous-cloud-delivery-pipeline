import json

import pytest

from deployctl.audit import AuditLog
from deployctl.backends import Backend
from deployctl.cli import main as cli_main
from deployctl.pipeline import DeliveryPipeline, DeploymentFailed
from deployctl.policy import PolicyViolation
from deployctl.registry import ROLLED_BACK
from deployctl.store import LocalStore

GOOD_V1 = "acr.io/model@sha256:" + "1" * 64
GOOD_V2 = "acr.io/model@sha256:" + "2" * 64
BROKEN = "acr.io/model@sha256:" + "b" * 64


class FakeBackend(Backend):
    """Pretends to deploy; images containing 'bbbb' fail their smoke test."""

    name = "fake"
    require_digest = True

    def __init__(self):
        self.live = {}

    def deploy(self, env, image):
        self.live[env] = image
        return f"fake://{env}/{image}"


def fake_smoke(endpoint, expected_model_version):
    if "bbbb" in endpoint:
        raise RuntimeError("readiness probe returned 503")


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path / "state")


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def pipeline(backend, store):
    return DeliveryPipeline(backend, store, smoke=fake_smoke)


def events(store):
    return [e["event"] for e in AuditLog(store).entries()]


# ---- promotion & approval gates --------------------------------------------

def test_full_promotion_path(pipeline, backend, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    release = pipeline.promote("staging", "production", approval_ref="run/42")

    assert backend.live == {"dev": GOOD_V1, "staging": GOOD_V1, "production": GOOD_V1}
    assert release.approval_ref == "run/42"
    assert release.source == "promotion:staging"
    assert events(store).count("deploy.succeeded") == 3


def test_cannot_skip_stages(pipeline):
    pipeline.deploy_build(GOOD_V1, "v1")
    with pytest.raises(PolicyViolation, match="one stage at a time"):
        pipeline.promote("dev", "production", approval_ref="run/1")


def test_production_requires_approval(pipeline, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    with pytest.raises(PolicyViolation, match="approval"):
        pipeline.promote("staging", "production")
    assert events(store)[-1] == "promotion.rejected"


def test_cannot_promote_from_empty_env(pipeline):
    with pytest.raises(PolicyViolation, match="no healthy release"):
        pipeline.promote("dev", "staging")


def test_mutable_tags_rejected(pipeline, store):
    with pytest.raises(PolicyViolation, match="digest"):
        pipeline.deploy_build("acr.io/model:latest", "v1")
    assert events(store) == ["deploy.rejected"]


def test_expected_image_guards_against_races(pipeline):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.deploy_build(GOOD_V2, "v2")  # a newer run landed in dev
    with pytest.raises(PolicyViolation, match="superseded"):
        pipeline.promote("dev", "staging", expected_image=GOOD_V1)


# ---- rollback ----------------------------------------------------------------

def test_failed_deploy_auto_rolls_back(pipeline, backend, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    with pytest.raises(DeploymentFailed, match="rolled back"):
        pipeline.deploy_build(BROKEN, "vbad")

    assert backend.live["dev"] == GOOD_V1
    assert pipeline.registry.current("dev").image == GOOD_V1
    assert events(store)[-4:] == ["deploy.started", "deploy.failed", "rollback.started", "rollback.completed"]


def test_failed_release_cannot_be_promoted(pipeline):
    pipeline.deploy_build(GOOD_V1, "v1")
    with pytest.raises(DeploymentFailed):
        pipeline.deploy_build(BROKEN, "vbad")
    release = pipeline.promote("dev", "staging")
    assert release.image == GOOD_V1  # only the healthy release is eligible


def test_first_deploy_failure_has_nothing_to_roll_back(pipeline, store):
    with pytest.raises(DeploymentFailed):
        pipeline.deploy_build(BROKEN, "vbad")
    assert "rollback.started" not in events(store)
    assert pipeline.registry.current("dev") is None


def test_manual_rollback_and_repeat(pipeline, backend):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.deploy_build(GOOD_V2, "v2")
    v3 = "acr.io/model@sha256:" + "3" * 64
    pipeline.deploy_build(v3, "v3")

    pipeline.rollback("dev", reason="latency regression")
    assert backend.live["dev"] == GOOD_V2
    assert any(r.status == ROLLED_BACK and r.image == v3 for r in pipeline.registry.history("dev"))

    pipeline.rollback("dev", reason="still bad")
    assert backend.live["dev"] == GOOD_V1


def test_rollback_without_history_is_rejected(pipeline):
    pipeline.deploy_build(GOOD_V1, "v1")
    with pytest.raises(PolicyViolation, match="no previous healthy release"):
        pipeline.rollback("dev", reason="oops")


# ---- audit log ---------------------------------------------------------------

def test_audit_records_actor_and_ci_context(pipeline, store, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTOR", "release-bot")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/models")
    monkeypatch.setenv("GITHUB_RUN_ID", "99")
    pipeline.deploy_build(GOOD_V1, "v1")
    ctx = AuditLog(store).entries()[-1]["context"]
    assert ctx["actor"] == "release-bot"
    assert ctx["run_url"] == "https://github.com/acme/models/actions/runs/99"


def test_audit_chain_detects_tampering(pipeline, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    log = AuditLog(store)
    assert log.verify() == []

    entries = log.entries()
    entries[1]["details"]["image"] = "attacker/image"
    store.write_text(log.key, "\n".join(json.dumps(e) for e in entries) + "\n")
    assert any("modified" in p for p in log.verify())


def test_audit_chain_detects_deleted_records(pipeline, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    log = AuditLog(store)
    entries = log.entries()
    del entries[1]
    store.write_text(log.key, "\n".join(json.dumps(e) for e in entries) + "\n")
    assert log.verify()


# ---- CLI ---------------------------------------------------------------------

def test_cli_exit_codes(tmp_path, capsys):
    store = f"local:{tmp_path}"
    cli_main(["--backend", "noop", "--store", store, "deploy", "--image", "img:v1", "--model-version", "v1"])
    with pytest.raises(SystemExit) as exc:
        cli_main(["--backend", "noop", "--store", store, "promote", "--from", "dev", "--to", "production"])
    assert exc.value.code == 3
    cli_main(["--store", store, "audit", "verify"])
    assert "hash chain verified" in capsys.readouterr().out
