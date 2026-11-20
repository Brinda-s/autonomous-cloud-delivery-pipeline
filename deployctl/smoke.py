"""Post-deploy smoke test: readiness, correct model version, and a real prediction."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Optional

SAMPLE = {"features": [5.1, 3.5, 1.4, 0.2]}


class SmokeTestFailed(Exception):
    pass


def _request(url: str, payload: Optional[dict] = None, timeout: float = 5.0) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def smoke_test(
    base_url: str,
    expected_model_version: Optional[str] = None,
    attempts: Optional[int] = None,
    delay: Optional[float] = None,
) -> dict:
    attempts = attempts or int(os.environ.get("DEPLOYCTL_SMOKE_ATTEMPTS", "20"))
    delay = delay if delay is not None else float(os.environ.get("DEPLOYCTL_SMOKE_DELAY", "3"))
    base = base_url.rstrip("/")
    last_error: Exception = SmokeTestFailed("no attempts made")

    for _ in range(attempts):
        try:
            _request(f"{base}/health/ready")
            version = _request(f"{base}/version")
            if expected_model_version and version["model_version"] != expected_model_version:
                # The old revision may still be draining - retry rather than fail immediately.
                raise SmokeTestFailed(
                    f"serving model {version['model_version']}, expected {expected_model_version}"
                )
            prediction = _request(f"{base}/predict", SAMPLE)
            if "prediction" not in prediction:
                raise SmokeTestFailed(f"malformed prediction response: {prediction}")
            return version
        except (urllib.error.URLError, ConnectionError, TimeoutError, SmokeTestFailed, ValueError, KeyError) as exc:
            last_error = exc
            time.sleep(delay)

    raise SmokeTestFailed(f"{base} failed smoke test after {attempts} attempts: {last_error}")
