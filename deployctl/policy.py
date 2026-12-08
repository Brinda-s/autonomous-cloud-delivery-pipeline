"""Promotion rules. Every check raises PolicyViolation with a human-readable reason."""

from __future__ import annotations

import re
from typing import Optional

from deployctl import ENVIRONMENTS
from deployctl.registry import Release

APPROVAL_REQUIRED = {"production"}
BREAKGLASS_ENVIRONMENTS = {"production"}
INCIDENT_ID = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")  # e.g. INC-1042, SEV1-7


class PolicyViolation(Exception):
    pass


def check_environment(env: str) -> None:
    if env not in ENVIRONMENTS:
        raise PolicyViolation(f"unknown environment {env!r}; expected one of {ENVIRONMENTS}")


def check_image_reference(image: str, require_digest: bool) -> None:
    # Tags are mutable; a digest guarantees staging and prod run the exact bytes dev tested.
    if require_digest and "@sha256:" not in image:
        raise PolicyViolation(f"image {image!r} must be pinned by digest (name@sha256:...)")


def check_promotion(
    source: str,
    target: str,
    source_release: Optional[Release],
    approval_ref: Optional[str],
    expected_image: Optional[str] = None,
    target_release: Optional[Release] = None,
) -> None:
    check_environment(source)
    check_environment(target)
    if ENVIRONMENTS.index(target) != ENVIRONMENTS.index(source) + 1:
        raise PolicyViolation(
            f"cannot promote {source} -> {target}; releases must move one stage at a time "
            f"({' -> '.join(ENVIRONMENTS)})"
        )
    if source_release is None:
        raise PolicyViolation(f"no healthy release in {source} to promote")
    if expected_image and source_release.image != expected_image:
        raise PolicyViolation(
            f"{source} is running {source_release.image}, not the expected {expected_image}; "
            "a newer deploy may have superseded this run"
        )
    if target in APPROVAL_REQUIRED and not approval_ref:
        raise PolicyViolation(f"promotion to {target} requires an approval reference")
    if target_release and not target_release.reviewed and source_release.image != target_release.image:
        # A break-glass hotfix is live. Shipping anything else first would silently drop the fix.
        raise PolicyViolation(
            f"{target} runs an unreviewed break-glass hotfix ({target_release.incident}: "
            f"{target_release.image}); promote that image through {source} first to reconcile it"
        )


def check_hotfix(
    env: str,
    image: str,
    incident: Optional[str],
    reason: Optional[str],
    approval_ref: Optional[str],
    require_digest: bool,
) -> None:
    check_environment(env)
    if env not in BREAKGLASS_ENVIRONMENTS:
        allowed = sorted(BREAKGLASS_ENVIRONMENTS)
        raise PolicyViolation(f"break-glass is only for {allowed}; use the normal path for {env}")
    if not incident or not INCIDENT_ID.match(incident):
        raise PolicyViolation(f"break-glass needs an incident id like INC-1042, got {incident!r}")
    if not reason or not reason.strip():
        raise PolicyViolation("break-glass needs a reason")
    if not approval_ref:
        raise PolicyViolation("break-glass needs an approval reference from the break-glass approvers")
    check_image_reference(image, require_digest)
