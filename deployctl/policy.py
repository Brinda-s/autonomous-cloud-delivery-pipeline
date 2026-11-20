"""Promotion rules. Every check raises PolicyViolation with a human-readable reason."""

from __future__ import annotations

from typing import Optional

from deployctl import ENVIRONMENTS
from deployctl.registry import Release

APPROVAL_REQUIRED = {"production"}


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
