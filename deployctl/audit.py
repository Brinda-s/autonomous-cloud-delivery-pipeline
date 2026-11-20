"""Tamper-evident audit log.

Every record carries the hash of the previous record (a hash chain), so any
edit, deletion or reordering of history is detected by ``verify()``.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
from datetime import datetime, timezone
from typing import List

from deployctl.store import Store

AUDIT_KEY = "audit/deployments.jsonl"
GENESIS_HASH = "0" * 64


def _digest(record: dict) -> str:
    payload = {k: v for k, v in record.items() if k != "hash"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def run_context() -> dict:
    """Who/what triggered this action - pulled from the GitHub Actions runtime when present."""
    env = os.environ
    ctx = {"actor": env.get("GITHUB_ACTOR") or getpass.getuser()}
    for var, name in (
        ("GITHUB_REPOSITORY", "repository"),
        ("GITHUB_WORKFLOW", "workflow"),
        ("GITHUB_RUN_ID", "run_id"),
        ("GITHUB_SHA", "commit"),
    ):
        if env.get(var):
            ctx[name] = env[var]
    if "run_id" in ctx and "repository" in ctx:
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        ctx["run_url"] = f"{server}/{ctx['repository']}/actions/runs/{ctx['run_id']}"
    return ctx


class AuditLog:
    def __init__(self, store: Store, key: str = AUDIT_KEY):
        self.store = store
        self.key = key

    def entries(self) -> List[dict]:
        text = self.store.read_text(self.key) or ""
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def record(self, event: str, **details) -> dict:
        entries = self.entries()
        record = {
            "seq": len(entries),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "context": run_context(),
            "details": details,
            "prev_hash": entries[-1]["hash"] if entries else GENESIS_HASH,
        }
        record["hash"] = _digest(record)
        lines = [json.dumps(e, sort_keys=True) for e in entries + [record]]
        self.store.write_text(self.key, "\n".join(lines) + "\n")
        return record

    def verify(self) -> List[str]:
        """Return a list of integrity problems; empty means the chain is intact."""
        problems = []
        prev = GENESIS_HASH
        for index, entry in enumerate(self.entries()):
            if entry.get("seq") != index:
                problems.append(f"entry {index}: sequence {entry.get('seq')} out of order")
            if entry.get("prev_hash") != prev:
                problems.append(f"entry {index}: prev_hash does not match previous entry (history altered)")
            if _digest(entry) != entry.get("hash"):
                problems.append(f"entry {index}: content hash mismatch (record modified)")
            prev = entry.get("hash")
        return problems
