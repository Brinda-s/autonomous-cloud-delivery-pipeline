#!/usr/bin/env python3
"""Standalone verifier for deployctl audit bundles.

Standard library only, Python 3.9+. It is shipped inside every exported
bundle as ``verify_audit.py`` so an auditor can check a deployment history
without access to the repository, the CI system or Azure:

    python3 verify_audit.py audit-bundle.zip --expect-key-fingerprint SHA256:<hex>

Checks:
  * every record's hash, and that each record links to the one before it
  * every signed checkpoint's RS256 signature against the public key
  * that each checkpoint's head hash is still in the log (no rewrite)
  * that the log has not been cut short below a signed checkpoint (no truncation)
  * that the public key is the one you expect (pin it out of band!)
  * that bundle files match the manifest

Exit code 0 means verified; 2 means a problem was found.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

GENESIS_HASH = "0" * 64
# ASN.1 DigestInfo prefix for SHA-256 (RFC 8017, section 9.2)
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def record_digest(record: dict) -> str:
    return hashlib.sha256(canonical({k: v for k, v in record.items() if k != "hash"})).hexdigest()


def checkpoint_payload(checkpoint: dict) -> bytes:
    return canonical({k: v for k, v in checkpoint.items() if k != "signature"})


def b64decode_any(text: str) -> bytes:
    """Decode base64 or base64url, with or without padding."""
    text = text.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4))


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def int_from_b64(text: str) -> int:
    return int.from_bytes(b64decode_any(text), "big")


def key_fingerprint(jwk: dict) -> str:
    n = int_from_b64(jwk["n"])
    e = int_from_b64(jwk["e"])
    material = n.to_bytes((n.bit_length() + 7) // 8, "big") + b"|" + e.to_bytes((e.bit_length() + 7) // 8, "big")
    return "SHA256:" + hashlib.sha256(material).hexdigest()


def pkcs1v15_encode(message: bytes, k: int) -> bytes:
    digest_info = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if k < len(digest_info) + 11:
        raise ValueError("key too short")
    return b"\x00\x01" + b"\xff" * (k - len(digest_info) - 3) + b"\x00" + digest_info


def rsa_verify(jwk: dict, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256 (JOSE "RS256")."""
    n = int_from_b64(jwk["n"])
    e = int_from_b64(jwk["e"])
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    recovered = pow(s, e, n).to_bytes(k, "big")
    return hmac.compare_digest(recovered, pkcs1v15_encode(message, k))


def verify_chain(entries: List[dict]) -> List[str]:
    problems = []
    prev = GENESIS_HASH
    for index, entry in enumerate(entries):
        if entry.get("seq") != index:
            problems.append(f"record {index}: sequence {entry.get('seq')} out of order (record missing or moved)")
        if entry.get("prev_hash") != prev:
            problems.append(f"record {index}: does not link to the previous record (history altered)")
        if record_digest(entry) != entry.get("hash"):
            problems.append(f"record {index}: content does not match its hash (record modified)")
        prev = entry.get("hash")
    return problems


def verify_records(
    entries: List[dict],
    checkpoints: List[dict],
    jwk: Optional[dict] = None,
    expected_fingerprint: Optional[str] = None,
) -> Tuple[List[str], List[str]]:
    """Return (problems, notes). No problems means the history verified."""
    problems = verify_chain(entries)
    notes: List[str] = []

    if jwk is not None:
        fingerprint = key_fingerprint(jwk)
        notes.append(f"signing key {jwk.get('kid', '?')} fingerprint {fingerprint}")
        if expected_fingerprint and fingerprint != expected_fingerprint:
            problems.append(f"public key fingerprint {fingerprint} is not the expected {expected_fingerprint}")
    elif checkpoints:
        notes.append("no public key supplied: checkpoint signatures were NOT checked")

    last_seq = -1
    for i, cp in enumerate(checkpoints):
        label = f"checkpoint {i} (record {cp.get('seq')}, signed {cp.get('signed_at')})"
        seq = cp.get("seq")
        if not isinstance(seq, int) or seq <= last_seq:
            problems.append(f"{label}: checkpoints out of order")
            continue
        last_seq = seq
        if jwk is not None:
            try:
                valid = rsa_verify(jwk, checkpoint_payload(cp), b64decode_any(cp.get("signature", "")))
            except (ValueError, KeyError):
                valid = False
            if not valid:
                problems.append(f"{label}: signature is not valid for this key")
        if seq >= len(entries):
            problems.append(f"{label}: log ends at record {len(entries) - 1} - records were removed (truncated)")
        elif entries[seq].get("hash") != cp.get("head_hash"):
            problems.append(f"{label}: record {seq} no longer matches the signed hash (history rewritten)")

    if checkpoints and not problems:
        unsigned = len(entries) - 1 - checkpoints[-1]["seq"]
        if unsigned > 0:
            notes.append(f"{unsigned} record(s) after the last checkpoint are hash-chained but not yet signed")
    if not checkpoints:
        notes.append("no signed checkpoints: the chain is internally consistent, but could have been rewritten whole")
    return problems, notes


def _parse_jsonl(text: str) -> List[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_bundle(path: Path) -> Dict[str, bytes]:
    if path.is_dir():
        return {p.name: p.read_bytes() for p in path.iterdir() if p.is_file()}
    with zipfile.ZipFile(path) as zf:
        return {Path(name).name: zf.read(name) for name in zf.namelist() if not name.endswith("/")}


def verify_bundle(files: Dict[str, bytes], expected_fingerprint: Optional[str] = None) -> Tuple[List[str], List[str]]:
    problems: List[str] = []
    manifest = json.loads(files["manifest.json"]) if "manifest.json" in files else None
    if manifest:
        for name, expected in manifest.get("files", {}).items():
            if name not in files:
                problems.append(f"bundle file {name} is missing")
            elif hashlib.sha256(files[name]).hexdigest() != expected:
                problems.append(f"bundle file {name} does not match the manifest")
    if "audit.jsonl" not in files:
        return problems + ["bundle has no audit.jsonl"], []
    entries = _parse_jsonl(files["audit.jsonl"].decode())
    checkpoints = _parse_jsonl(files.get("checkpoints.jsonl", b"").decode())
    jwk = json.loads(files["public_key.json"]) if "public_key.json" in files else None
    chain_problems, notes = verify_records(entries, checkpoints, jwk, expected_fingerprint)
    if not expected_fingerprint and jwk is not None:
        notes.append("key fingerprint not pinned: pass --expect-key-fingerprint with the value published by the owner")
    notes.insert(0, f"{len(entries)} audit records, {len(checkpoints)} signed checkpoint(s)")
    return problems + chain_problems, notes


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a deployctl audit bundle.")
    parser.add_argument("bundle", type=Path, help="bundle .zip or an extracted bundle directory")
    parser.add_argument("--expect-key-fingerprint", help="SHA256:<hex> fingerprint of the trusted signing key")
    args = parser.parse_args(argv)

    problems, notes = verify_bundle(load_bundle(args.bundle), args.expect_key_fingerprint)
    for note in notes:
        print(f"  - {note}")
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}")
        print("RESULT: NOT VERIFIED")
        return 2
    print("RESULT: VERIFIED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
