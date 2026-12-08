from pathlib import Path

import pytest

from deployctl.audit import AuditLog
from deployctl.backends import Backend
from deployctl.pipeline import DeliveryPipeline
from deployctl.signing import LocalSigner
from deployctl.store import LocalStore

GOOD_V1 = "acr.io/model@sha256:" + "1" * 64
GOOD_V2 = "acr.io/model@sha256:" + "2" * 64
HOTFIX = "acr.io/model@sha256:" + "f" * 64
BROKEN = "acr.io/model@sha256:" + "b" * 64


class FakeBackend(Backend):
    """Pretends to deploy; images containing 'bbbb' fail their smoke test.

    ``live`` is what is "actually running", so tests can simulate someone
    changing an environment behind deployctl's back.
    """

    name = "fake"
    require_digest = True
    supports_drift = True

    def __init__(self):
        self.live = {}

    def deploy(self, env, image):
        self.live[env] = image
        return f"fake://{env}/{image}"

    def current_image(self, env):
        return self.live.get(env)


def fake_smoke(endpoint, expected_model_version):
    if "bbbb" in endpoint:
        raise RuntimeError("readiness probe returned 503")


def events(store):
    return [e["event"] for e in AuditLog(store).entries()]


@pytest.fixture(autouse=True)
def isolated_from_ci_config(monkeypatch):
    """CI sets DEPLOYCTL_* for real deployments; tests must never pick those up."""
    for var in ("DEPLOYCTL_BACKEND", "DEPLOYCTL_STORE", "DEPLOYCTL_SIGNER"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path / "state")


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def pipeline(backend, store):
    return DeliveryPipeline(backend, store, smoke=fake_smoke)


@pytest.fixture(scope="session")
def signer_path(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("keys") / "signing.json"
    LocalSigner.generate(str(path), bits=1024)  # small key: fast tests
    return path


@pytest.fixture(scope="session")
def signer(signer_path):
    return LocalSigner(str(signer_path))


@pytest.fixture(scope="session")
def artifacts(tmp_path_factory) -> Path:
    from model.train import train  # lazy: deployctl tests run without scikit-learn

    out = tmp_path_factory.mktemp("artifacts")
    train(out)
    return out
