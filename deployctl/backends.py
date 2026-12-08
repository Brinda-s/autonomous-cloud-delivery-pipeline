"""Deployment targets.

``deploy`` returns the base URL to smoke-test (or None). ``current_image``
reports what is *actually* running, for drift detection; it returns None when
nothing is running.
"""

from __future__ import annotations

import os
import subprocess
from typing import Optional


class BackendError(Exception):
    pass


def _run(cmd: list, check: bool = True) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise BackendError(f"{' '.join(cmd[:3])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


class Backend:
    name = "base"
    require_digest = True
    supports_drift = True

    def deploy(self, env: str, image: str) -> Optional[str]:
        raise NotImplementedError

    def current_image(self, env: str) -> Optional[str]:
        raise NotImplementedError


class NoopBackend(Backend):
    """Records intent only - for dry runs."""

    name = "noop"
    require_digest = False
    supports_drift = False

    def deploy(self, env: str, image: str) -> Optional[str]:
        return None

    def current_image(self, env: str) -> Optional[str]:
        return None


class DockerBackend(Backend):
    """Runs each environment as a local container on its own port - for demos."""

    name = "docker"
    require_digest = False  # locally built images have no registry digest
    PORTS = {"dev": 8001, "staging": 8002, "production": 8003}

    def deploy(self, env: str, image: str) -> Optional[str]:
        container = f"acdp-{env}"
        _run(["docker", "rm", "-f", container], check=False)
        _run([
            "docker", "run", "-d", "--name", container,
            "-p", f"{self.PORTS[env]}:8000",
            "-e", f"DEPLOY_ENV={env}",
            image,
        ])
        return f"http://localhost:{self.PORTS[env]}"

    def current_image(self, env: str) -> Optional[str]:
        out = _run(["docker", "inspect", "-f", "{{.Config.Image}}", f"acdp-{env}"], check=False)
        return out or None


class AzureContainerAppsBackend(Backend):
    """One Container App per environment, named ``<prefix>-<env>``."""

    name = "azure"
    require_digest = True

    def __init__(self, resource_group: str, app_prefix: str):
        self.resource_group = resource_group
        self.app_prefix = app_prefix

    def _common(self, env: str) -> list:
        return ["--name", f"{self.app_prefix}-{env}", "--resource-group", self.resource_group, "--only-show-errors"]

    def deploy(self, env: str, image: str) -> Optional[str]:
        _run(["az", "containerapp", "update", *self._common(env), "--image", image,
              "--set-env-vars", f"DEPLOY_ENV={env}", "-o", "none"])
        fqdn = _run(["az", "containerapp", "show", *self._common(env),
                     "--query", "properties.configuration.ingress.fqdn", "-o", "tsv"])
        if not fqdn:
            raise BackendError(f"{self.app_prefix}-{env} has no ingress FQDN")
        return f"https://{fqdn}"

    def current_image(self, env: str) -> Optional[str]:
        out = _run(["az", "containerapp", "show", *self._common(env),
                    "--query", "properties.template.containers[0].image", "-o", "tsv"])
        return out or None


def backend_from_name(name: str) -> Backend:
    if name == "noop":
        return NoopBackend()
    if name == "docker":
        return DockerBackend()
    if name == "azure":
        try:
            return AzureContainerAppsBackend(os.environ["AZURE_RESOURCE_GROUP"], os.environ["APP_NAME_PREFIX"])
        except KeyError as missing:
            raise BackendError(f"azure backend needs env var {missing}") from None
    raise BackendError(f"unknown backend {name!r}")
