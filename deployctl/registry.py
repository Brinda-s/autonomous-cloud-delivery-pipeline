"""Release registry: what is (and was) running in each environment."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

from deployctl.store import Store

REGISTRY_KEY = "state/releases.json"

HEALTHY = "healthy"
FAILED = "failed"
ROLLED_BACK = "rolled_back"


def new_release_id() -> str:
    return uuid.uuid4().hex[:12]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Release:
    image: str
    model_version: str
    source: str  # "build", "promotion:<env>", "rollback", "breakglass:<incident>"
    status: str = HEALTHY
    approval_ref: Optional[str] = None
    deployed_at: str = field(default_factory=utcnow)
    id: str = field(default_factory=new_release_id)
    # False for a break-glass hotfix that skipped staging; cleared when the
    # same image is promoted through the normal path ("reconciled").
    reviewed: bool = True
    incident: Optional[str] = None


class ReleaseRegistry:
    def __init__(self, store: Store, key: str = REGISTRY_KEY):
        self.store = store
        self.key = key

    def _load(self) -> dict:
        return self.store.read_json(self.key, {"environments": {}})

    def history(self, env: str) -> List[Release]:
        raw = self._load()["environments"].get(env, [])
        return [Release(**r) for r in raw]

    def record(self, env: str, release: Release) -> None:
        data = self._load()
        data["environments"].setdefault(env, []).append(asdict(release))
        self.store.write_json(self.key, data)

    def mark(self, env: str, release_id: str, status: str) -> None:
        data = self._load()
        for raw in data["environments"].get(env, []):
            if raw["id"] == release_id:
                raw["status"] = status
        self.store.write_json(self.key, data)

    def current(self, env: str) -> Optional[Release]:
        """The live release: failed rollouts are always reverted, so it's the latest healthy one."""
        for release in reversed(self.history(env)):
            if release.status == HEALTHY:
                return release
        return None

    def previous_healthy(self, env: str) -> Optional[Release]:
        """Rollback target: the newest healthy release running a *different* image than now."""
        current = self.current(env)
        if current is None:
            return None
        for release in reversed(self.history(env)):
            if release.status == HEALTHY and release.id != current.id and release.image != current.image:
                return release
        return None
