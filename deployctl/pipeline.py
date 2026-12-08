"""Orchestrates rollouts: policy check -> deploy -> smoke test -> record, with auto-rollback."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, List, Optional

from deployctl import ENVIRONMENTS, policy
from deployctl.audit import AuditLog
from deployctl.backends import Backend
from deployctl.registry import FAILED, HEALTHY, ROLLED_BACK, Release, ReleaseRegistry, new_release_id, utcnow
from deployctl.smoke import smoke_test
from deployctl.store import Store

SmokeFn = Callable[[str, Optional[str]], object]

IN_SYNC = "in_sync"
DRIFT = "drift"
NOT_DEPLOYED = "not_deployed"
UNKNOWN = "unknown"


class DeploymentFailed(Exception):
    pass


class DeliveryPipeline:
    def __init__(self, backend: Backend, store: Store, smoke: SmokeFn = smoke_test):
        self.backend = backend
        self.registry = ReleaseRegistry(store)
        self.audit = AuditLog(store)
        self.smoke = smoke

    # ---- normal path -------------------------------------------------------

    def deploy_build(self, image: str, model_version: str) -> Release:
        """Entry point for freshly built images: always lands in dev first."""
        try:
            policy.check_image_reference(image, self.backend.require_digest)
        except policy.PolicyViolation as exc:
            self.audit.record("deploy.rejected", environment="dev", image=image, reason=str(exc))
            raise
        return self._rollout("dev", image, model_version, source="build")

    def promote(
        self,
        source: str,
        target: str,
        approval_ref: Optional[str] = None,
        expected_image: Optional[str] = None,
    ) -> Release:
        release = self.registry.current(source)
        target_before = self.registry.current(target) if target in ENVIRONMENTS else None
        try:
            policy.check_promotion(source, target, release, approval_ref, expected_image, target_before)
        except policy.PolicyViolation as exc:
            self.audit.record("promotion.rejected", source=source, target=target, reason=str(exc))
            raise
        self.audit.record(
            "promotion.approved",
            source=source,
            target=target,
            image=release.image,
            model_version=release.model_version,
            approval_ref=approval_ref,
        )
        promoted = self._rollout(target, release.image, release.model_version,
                                 source=f"promotion:{source}", approval_ref=approval_ref)
        if target_before and not target_before.reviewed and target_before.image == promoted.image:
            self.audit.record("breakglass.reconciled", environment=target, image=promoted.image,
                              incident=target_before.incident, approval_ref=approval_ref)
        return promoted

    def rollback(self, env: str, reason: str) -> Release:
        policy.check_environment(env)
        current = self.registry.current(env)
        target = self.registry.previous_healthy(env)
        if current is None or target is None:
            self.audit.record("rollback.rejected", environment=env, reason="no previous healthy release")
            raise policy.PolicyViolation(f"{env} has no previous healthy release to roll back to")

        self.audit.record("rollback.started", environment=env, from_image=current.image,
                          to_image=target.image, reason=reason, trigger="manual")
        try:
            self._deploy_and_verify(env, target.image, target.model_version)
        except Exception as exc:
            self.audit.record("rollback.failed", environment=env, to_image=target.image, error=str(exc))
            raise DeploymentFailed(f"rollback of {env} failed: {exc}") from exc

        self.registry.mark(env, current.id, ROLLED_BACK)
        restored = replace(target, id=new_release_id(),
                           source="rollback", status=HEALTHY, deployed_at=utcnow())
        self.registry.record(env, restored)
        self.audit.record("rollback.completed", environment=env, image=target.image,
                          model_version=target.model_version)
        return restored

    # ---- break-glass -------------------------------------------------------

    def hotfix(
        self,
        image: str,
        model_version: str,
        incident: str,
        reason: str,
        approval_ref: Optional[str],
        env: str = "production",
    ) -> Release:
        """Emergency path straight to production. Skips staging, but nothing else:
        it is approved, smoke-tested, auto-rolled-back on failure, and logged. The
        release stays 'unreviewed' until the same image goes through staging."""
        try:
            policy.check_hotfix(env, image, incident, reason, approval_ref, self.backend.require_digest)
        except policy.PolicyViolation as exc:
            self.audit.record("breakglass.rejected", environment=env, image=image, incident=incident,
                              reason=str(exc))
            raise
        live = self.registry.current(env)
        self.audit.record("breakglass.invoked", environment=env, image=image, model_version=model_version,
                          incident=incident, reason=reason, approval_ref=approval_ref,
                          previous_image=live.image if live else None)
        return self._rollout(env, image, model_version, source=f"breakglass:{incident}",
                             approval_ref=approval_ref, reviewed=False, incident=incident)

    # ---- drift -------------------------------------------------------------

    def detect_drift(self) -> List[dict]:
        """Compare what each environment actually runs with what the registry says it should.

        Anything changed outside deployctl (a portal edit, a direct `az containerapp update`)
        shows up here and is written to the audit log once per distinct finding.
        """
        results = []
        for env in ENVIRONMENTS:
            expected = self.registry.current(env)
            expected_image = expected.image if expected else None
            if not self.backend.supports_drift:
                results.append({"environment": env, "status": UNKNOWN, "expected": expected_image, "actual": None})
                continue
            actual = self.backend.current_image(env)
            if expected_image is None and actual is None:
                status = NOT_DEPLOYED
            elif actual == expected_image:
                status = IN_SYNC
            else:
                status = DRIFT

            last = self.audit.last_event_for(env)
            last_was_drift = bool(last and last["event"] == "drift.detected")
            if status == DRIFT and not (last_was_drift and last["details"].get("actual_image") == actual):
                self.audit.record("drift.detected", environment=env, expected_image=expected_image,
                                  actual_image=actual)
            elif status == IN_SYNC and last_was_drift:
                self.audit.record("drift.resolved", environment=env, image=actual)
            results.append({"environment": env, "status": status, "expected": expected_image, "actual": actual})
        return results

    # ---- internals ---------------------------------------------------------

    def _deploy_and_verify(self, env: str, image: str, model_version: str) -> Optional[str]:
        endpoint = self.backend.deploy(env, image)
        if endpoint:
            self.smoke(endpoint, model_version)
        return endpoint

    def _rollout(self, env: str, image: str, model_version: str, source: str,
                 approval_ref: Optional[str] = None, reviewed: bool = True,
                 incident: Optional[str] = None) -> Release:
        previous = self.registry.current(env)
        self.audit.record("deploy.started", environment=env, image=image, model_version=model_version,
                          source=source, backend=self.backend.name,
                          previous_image=previous.image if previous else None)
        try:
            endpoint = self._deploy_and_verify(env, image, model_version)
        except Exception as exc:
            self.registry.record(env, Release(image=image, model_version=model_version, source=source,
                                              status=FAILED, approval_ref=approval_ref,
                                              reviewed=reviewed, incident=incident))
            self.audit.record("deploy.failed", environment=env, image=image, error=str(exc))
            if previous is not None:
                self._auto_rollback(env, previous, exc)
                raise DeploymentFailed(
                    f"deploy of {image} to {env} failed ({exc}); rolled back to {previous.image}"
                ) from exc
            raise DeploymentFailed(f"deploy of {image} to {env} failed: {exc}") from exc

        release = Release(image=image, model_version=model_version, source=source,
                          approval_ref=approval_ref, reviewed=reviewed, incident=incident)
        self.registry.record(env, release)
        self.audit.record("deploy.succeeded", environment=env, image=image,
                          model_version=model_version, endpoint=endpoint, release_id=release.id,
                          reviewed=reviewed)
        return release

    def _auto_rollback(self, env: str, previous: Release, cause: Exception) -> None:
        self.audit.record("rollback.started", environment=env, to_image=previous.image,
                          reason=str(cause), trigger="automatic")
        try:
            self._deploy_and_verify(env, previous.image, previous.model_version)
        except Exception as exc:
            self.audit.record("rollback.failed", environment=env, to_image=previous.image, error=str(exc))
            raise DeploymentFailed(
                f"deploy to {env} failed AND automatic rollback failed ({exc}); manual intervention required"
            ) from exc
        self.registry.record(env, replace(previous, id=new_release_id(),
                                          source="rollback", status=HEALTHY, deployed_at=utcnow()))
        self.audit.record("rollback.completed", environment=env, image=previous.image,
                          model_version=previous.model_version)
