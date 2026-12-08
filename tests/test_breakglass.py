import pytest
from conftest import BROKEN, GOOD_V1, HOTFIX, events

from deployctl.audit import AuditLog
from deployctl.pipeline import DeploymentFailed
from deployctl.policy import PolicyViolation


@pytest.fixture
def in_production(pipeline):
    """GOOD_V1 live everywhere through the normal path."""
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    pipeline.promote("staging", "production", approval_ref="run/1")
    return pipeline


def hotfix(pipeline, **overrides):
    args = dict(image=HOTFIX, model_version="v1-fix", incident="INC-1042",
                reason="scores out of range", approval_ref="run/bg-7")
    args.update(overrides)
    return pipeline.hotfix(**args)


def test_hotfix_goes_straight_to_production_and_is_logged(in_production, backend, store):
    release = hotfix(in_production)

    assert backend.live["production"] == HOTFIX
    assert backend.live["staging"] == GOOD_V1  # staging was skipped
    assert release.reviewed is False and release.incident == "INC-1042"
    invoked = [e for e in AuditLog(store).entries() if e["event"] == "breakglass.invoked"][0]
    assert invoked["details"]["incident"] == "INC-1042"
    assert invoked["details"]["previous_image"] == GOOD_V1
    assert invoked["details"]["approval_ref"] == "run/bg-7"


@pytest.mark.parametrize("overrides, message", [
    ({"incident": None}, "incident id"),
    ({"incident": "urgent!!"}, "incident id"),
    ({"reason": " "}, "reason"),
    ({"approval_ref": None}, "approval"),
    ({"image": "acr.io/model:hotfix"}, "digest"),
])
def test_hotfix_still_has_rules(in_production, store, overrides, message):
    with pytest.raises(PolicyViolation, match=message):
        hotfix(in_production, **overrides)
    assert events(store)[-1] == "breakglass.rejected"


def test_hotfix_only_targets_production(in_production):
    with pytest.raises(PolicyViolation, match="only for"):
        hotfix(in_production, env="staging")


def test_failed_hotfix_is_rolled_back_like_any_deploy(in_production, backend, store):
    with pytest.raises(DeploymentFailed, match="rolled back"):
        hotfix(in_production, image=BROKEN)
    assert backend.live["production"] == GOOD_V1
    assert in_production.registry.current("production").reviewed is True
    assert events(store)[-2:] == ["rollback.started", "rollback.completed"]


def test_normal_promotion_cannot_overwrite_unreviewed_hotfix(in_production, store):
    hotfix(in_production)
    in_production.deploy_build("acr.io/model@sha256:" + "3" * 64, "v3")
    in_production.promote("dev", "staging")
    with pytest.raises(PolicyViolation, match="reconcile"):
        in_production.promote("staging", "production", approval_ref="run/2")


def test_promoting_the_hotfix_through_staging_reconciles_it(in_production, store):
    hotfix(in_production)
    in_production.deploy_build(HOTFIX, "v1-fix")
    in_production.promote("dev", "staging")
    release = in_production.promote("staging", "production", approval_ref="run/3")

    assert release.reviewed is True
    reconciled = [e for e in AuditLog(store).entries() if e["event"] == "breakglass.reconciled"]
    assert reconciled and reconciled[0]["details"]["incident"] == "INC-1042"


def test_rolling_back_a_hotfix_restores_reviewed_release(in_production):
    hotfix(in_production)
    restored = in_production.rollback("production", reason="hotfix made it worse")
    assert restored.image == GOOD_V1 and restored.reviewed is True
