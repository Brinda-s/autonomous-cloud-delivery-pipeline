"""Signed checkpoints and the offline-verifiable audit bundle."""

import base64
import json
import subprocess
import sys
import zipfile

import pytest
from conftest import GOOD_V1, GOOD_V2

from deployctl import verifier
from deployctl.audit import AuditLog
from deployctl.bundle import export_bundle
from deployctl.signing import LocalSigner
from deployctl.verifier import record_digest


@pytest.fixture
def history(pipeline, signer, store):
    pipeline.deploy_build(GOOD_V1, "v1")
    pipeline.promote("dev", "staging")
    AuditLog(store).checkpoint(signer)
    pipeline.promote("staging", "production", approval_ref="run/9")
    AuditLog(store).checkpoint(signer)
    return AuditLog(store)


def rewrite(log: AuditLog, entries):
    log.store.write_text(log.key, "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))


def rechain(entries):
    """What an attacker with write access would do: recompute every hash so the chain looks valid."""
    prev = verifier.GENESIS_HASH
    for i, entry in enumerate(entries):
        entry["seq"], entry["prev_hash"] = i, prev
        entry["hash"] = record_digest(entry)
        prev = entry["hash"]
    return entries


def test_signatures_verify(history, signer):
    problems, notes = history.verify_detailed(signer.public_jwk())
    assert problems == []
    assert any("fingerprint" in n for n in notes)


def test_signature_roundtrip(signer):
    message = b"deploy"
    signature = signer.sign(message)
    assert verifier.rsa_verify(signer.public_jwk(), message, signature)
    assert not verifier.rsa_verify(signer.public_jwk(), b"deploy!", signature)
    tampered = bytes([signature[0] ^ 1]) + signature[1:]
    assert not verifier.rsa_verify(signer.public_jwk(), message, tampered)


def test_truncation_is_caught(history, signer):
    entries = history.entries()
    rewrite(history, entries[:3])  # drop the production promotion
    problems = history.verify(signer.public_jwk())
    assert any("truncated" in p for p in problems)
    # the plain hash chain alone cannot see this - the checkpoint is what catches it
    assert verifier.verify_chain(history.entries()) == []


def test_whole_chain_rewrite_is_caught(history, signer):
    entries = history.entries()
    entries[2]["details"]["image"] = GOOD_V2
    rewrite(history, rechain(entries))
    assert verifier.verify_chain(history.entries()) == []  # internally consistent...
    assert any("rewritten" in p for p in history.verify(signer.public_jwk()))  # ...but contradicts a signature


def test_forged_checkpoint_with_another_key_is_caught(history, signer, tmp_path):
    attacker = LocalSigner.generate(str(tmp_path / "evil.json"), bits=1024)
    cps = history.checkpoints()
    cps[-1]["signature"] = base64.b64encode(attacker.sign(verifier.checkpoint_payload(cps[-1]))).decode()
    history.store.write_text(history.checkpoint_key, "".join(json.dumps(c) + "\n" for c in cps))
    assert any("signature is not valid" in p for p in history.verify(signer.public_jwk()))


def test_refuses_to_sign_a_broken_log(history, signer):
    entries = history.entries()
    entries[1]["details"]["image"] = "evil"
    rewrite(history, entries)
    with pytest.raises(ValueError, match="refusing to sign"):
        history.checkpoint(signer)


def test_bundle_verifies_offline_with_pinned_key(history, signer, tmp_path):
    bundle = tmp_path / "audit-bundle.zip"
    manifest = export_bundle(history, signer, bundle)
    assert manifest["key_fingerprint"] == signer.fingerprint()

    # run the copy of the verifier that ships *inside* the bundle, as an auditor would
    extracted = tmp_path / "extracted"
    with zipfile.ZipFile(bundle) as zf:
        zf.extractall(extracted)
    script = extracted / "verify_audit.py"
    ok = subprocess.run([sys.executable, "-I", str(script), str(bundle),
                         "--expect-key-fingerprint", signer.fingerprint()], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "RESULT: VERIFIED" in ok.stdout

    wrong = subprocess.run([sys.executable, "-I", str(script), str(bundle),
                            "--expect-key-fingerprint", "SHA256:" + "0" * 64], capture_output=True, text=True)
    assert wrong.returncode == 2


def test_bundle_detects_edited_file(history, signer, tmp_path):
    bundle = tmp_path / "audit-bundle.zip"
    export_bundle(history, signer, bundle)
    files = verifier.load_bundle(bundle)
    lines = files["audit.jsonl"].decode().splitlines()
    record = json.loads(lines[0])
    record["context"]["actor"] = "someone-else"
    files["audit.jsonl"] = ("\n".join([json.dumps(record, sort_keys=True)] + lines[1:]) + "\n").encode()

    problems, _ = verifier.verify_bundle(files, signer.fingerprint())
    assert any("manifest" in p for p in problems)
    assert any("record 0" in p for p in problems)


def test_cli_checkpoint_bundle_roundtrip(tmp_path, signer_path, capsys):
    from deployctl.cli import main as cli_main

    base = ["--backend", "noop", "--store", f"local:{tmp_path / 'state'}", "--signer", f"local:{signer_path}"]
    cli_main(base + ["deploy", "--image", "img:v1", "--model-version", "v1"])
    cli_main(base + ["audit", "checkpoint"])
    cli_main(base + ["audit", "verify"])
    cli_main(base + ["audit", "bundle", "--out", str(tmp_path / "b.zip")])
    out = capsys.readouterr().out
    assert "Signed checkpoint" in out and "signatures verified" in out
    assert verifier.main([str(tmp_path / "b.zip")]) == 0
