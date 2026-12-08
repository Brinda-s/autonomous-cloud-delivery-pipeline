"""Tamper-evident audit log.

Every record carries the hash of the previous record (a hash chain), so any
edit, deletion or reordering of history is detected. Periodic *signed
checkpoints* pin the head of the chain with a key the log's writers cannot
forge, which also catches truncation or a wholesale rewrite of the chain.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from deployctl.store import Store
from deployctl.verifier import GENESIS_HASH, checkpoint_payload, record_digest, verify_records

AUDIT_KEY = "audit/deployments.jsonl"
CHECKPOINT_KEY = "audit/checkpoints.jsonl"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def _read_jsonl(store: Store, key: str) -> List[dict]:
    text = store.read_text(key) or ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _write_jsonl(store: Store, key: str, rows: List[dict]) -> None:
    store.write_text(key, "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


class AuditLog:
    def __init__(self, store: Store, key: str = AUDIT_KEY, checkpoint_key: str = CHECKPOINT_KEY):
        self.store = store
        self.key = key
        self.checkpoint_key = checkpoint_key

    def entries(self) -> List[dict]:
        return _read_jsonl(self.store, self.key)

    def checkpoints(self) -> List[dict]:
        return _read_jsonl(self.store, self.checkpoint_key)

    def record(self, event: str, **details) -> dict:
        entries = self.entries()
        record = {
            "seq": len(entries),
            "timestamp": _now(),
            "event": event,
            "context": run_context(),
            "details": details,
            "prev_hash": entries[-1]["hash"] if entries else GENESIS_HASH,
        }
        record["hash"] = record_digest(record)
        _write_jsonl(self.store, self.key, entries + [record])
        return record

    def last_event_for(self, environment: str) -> Optional[dict]:
        for entry in reversed(self.entries()):
            if entry["details"].get("environment") == environment:
                return entry
        return None

    def checkpoint(self, signer) -> dict:
        """Sign the current head of the chain. Refuses to sign a chain that doesn't verify."""
        entries = self.entries()
        if not entries:
            raise ValueError("audit log is empty; nothing to checkpoint")
        existing = self.checkpoints()
        problems, _ = verify_records(entries, existing)
        if problems:
            raise ValueError("refusing to sign a log that fails verification: " + "; ".join(problems))
        head = entries[-1]
        if existing and existing[-1]["seq"] == head["seq"]:
            return existing[-1]
        checkpoint = {
            "seq": head["seq"],
            "head_hash": head["hash"],
            "entries": len(entries),
            "signed_at": _now(),
            "key_id": signer.key_id,
            "alg": "RS256",
        }
        checkpoint["signature"] = base64.b64encode(signer.sign(checkpoint_payload(checkpoint))).decode()
        _write_jsonl(self.store, self.checkpoint_key, existing + [checkpoint])
        return checkpoint

    def verify(self, jwk: Optional[dict] = None) -> List[str]:
        """Integrity problems; empty means verified. Signatures are checked when a public key is given."""
        return self.verify_detailed(jwk)[0]

    def verify_detailed(self, jwk: Optional[dict] = None) -> Tuple[List[str], List[str]]:
        return verify_records(self.entries(), self.checkpoints(), jwk)
