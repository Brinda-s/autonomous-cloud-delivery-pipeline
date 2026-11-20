from pathlib import Path

import pytest

from model.train import train


@pytest.fixture(scope="session")
def artifacts(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("artifacts")
    train(out)
    return out
