"""Export a self-contained audit bundle that anyone can verify offline."""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from deployctl import verifier
from deployctl.audit import AuditLog

README = """deployctl audit bundle
======================

audit.jsonl        every deployment event, hash-chained
checkpoints.jsonl  signed snapshots of the chain head (RS256)
public_key.json    the public half of the signing key (JWK)
manifest.json      sha256 of every file in this bundle
verify_audit.py    standalone verifier, Python 3.9+, standard library only

Verify:

    python3 verify_audit.py <this-bundle>.zip --expect-key-fingerprint {fingerprint}

Get the expected fingerprint from the system owner through a channel you
trust, not from this bundle: a forger could ship their own key. The verifier
is short and readable; review it, or compare it with the published copy,
before relying on it.
"""


def export_bundle(audit: AuditLog, signer, out: Path) -> dict:
    entries = audit.entries()
    checkpoints = audit.checkpoints()
    jwk: Optional[dict] = signer.public_jwk() if signer else None
    fingerprint = verifier.key_fingerprint(jwk) if jwk else "(unsigned bundle)"

    files = {
        "audit.jsonl": "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries).encode(),
        "checkpoints.jsonl": "".join(json.dumps(c, sort_keys=True) + "\n" for c in checkpoints).encode(),
        "verify_audit.py": Path(verifier.__file__).read_bytes(),
        "README.txt": README.format(fingerprint=fingerprint).encode(),
    }
    if jwk:
        files["public_key.json"] = json.dumps(jwk, indent=2, sort_keys=True).encode()

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": len(entries),
        "checkpoints": len(checkpoints),
        "key_fingerprint": fingerprint,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
    }
    files["manifest.json"] = json.dumps(manifest, indent=2).encode()

    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(files.items()):
            zf.writestr(name, data)
    return manifest
