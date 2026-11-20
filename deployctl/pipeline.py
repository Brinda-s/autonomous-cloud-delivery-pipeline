"""Orchestrates rollouts: policy check -> deploy -> smoke test -> record, with auto-rollback."""

from __future__ import annotations

from dataclasses import replace
from typing import Callable, Optional

from deployctl import policy
from deployctl.audit import AuditLog
from deployctl.backends import Backend
from deployctl.registry import FAILED, HEALTHY, ROLLED_BACK, Release, ReleaseRegistry, new_release_id, utcnow
from deployctl.smoke import smoke_test
from deployctl.store import Store

SmokeFn = Callable[[str, Optional[str]], object]


class DeploymentFailed(Exception):
    pass


class DeliveryPipeline:
    def __init__(self, backend: Backend, store: Store, smoke: SmokeFn = smoke_test):
        self.backend = backend
        self.registry = ReleaseRegistry(store)
        self.audit = AuditLog(store)
        self.smoke = smoke

    # ---- public operations -------------------------------------------------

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
        try:
            policy.check_promotion(source, target, release, approval_ref, expected_image)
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
        return self._rollout(target, release.image, release.model_version,
                             source=f"promotion:{source}", approval_ref=approval_ref)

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

    # ---- internals ---------------------------------------------------------

    def _deploy_and_verify(self, env: str, image: str, model_version: str) -> Optional[str]:
        endpoint = self.backend.deploy(env, image)
        if endpoint:
            self.smoke(endpoint, model_version)
        return endpoint

    def _rollout(self, env: str, image: str, model_version: str, source: str,
                 approval_ref: Optional[str] = None) -> Release:
        previous = self.registry.current(env)
        self.audit.record("deploy.started", environment=env, image=image, model_version=model_version,
                          source=source, backend=self.backend.name,
                          previous_image=previous.image if previous else None)
        try:
            endpoint = self._deploy_and_verify(env, image, model_version)
        except Exception as exc:
            self.registry.record(env, Release(image=image, model_version=model_version, source=source,
                                              status=FAILED, approval_ref=approval_ref))
            self.audit.record("deploy.failed", environment=env, image=image, error=str(exc))
            if previous is not None:
                self._auto_rollback(env, previous, exc)
                raise DeploymentFailed(
                    f"deploy of {image} to {env} failed ({exc}); rolled back to {previous.image}"
                ) from exc
            raise DeploymentFailed(f"deploy of {image} to {env} failed: {exc}") from exc

        release = Release(image=image, model_version=model_version, source=source,
                          approval_ref=approval_ref)
        self.registry.record(env, release)
        self.audit.record("deploy.succeeded", environment=env, image=image,
                          model_version=model_version, endpoint=endpoint, release_id=release.id)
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
