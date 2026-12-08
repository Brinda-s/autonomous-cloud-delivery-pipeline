"""Signers for audit checkpoints (RS256).

``azkv://<vault>/<key>``  Azure Key Vault: the private key never leaves the
                          vault; the pipeline identity may only call sign.
``local:<path>``          A key file on disk, for local demos and tests.
                          Pure-Python RSA, not constant-time: never use it
                          to protect anything real.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Optional

from deployctl.verifier import b64decode_any, b64url, key_fingerprint, pkcs1v15_encode


class SigningError(Exception):
    pass


class Signer:
    key_id = "unknown"

    def sign(self, message: bytes) -> bytes:
        raise NotImplementedError

    def public_jwk(self) -> dict:
        raise NotImplementedError

    def fingerprint(self) -> str:
        return key_fingerprint(self.public_jwk())


# ---- local (demo) ------------------------------------------------------------

_SMALL_PRIMES = [p for p in range(3, 2000, 2) if all(p % q for q in range(3, int(p ** 0.5) + 1, 2))]


def _probably_prime(n: int, rounds: int = 40) -> bool:
    if n < 2:
        return False
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _random_prime(bits: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probably_prime(candidate):
            return candidate


class LocalSigner(Signer):
    def __init__(self, path: str):
        data = json.loads(Path(path).read_text())
        self.n = int(data["n"], 16)
        self.e = int(data["e"], 16)
        self.d = int(data["d"], 16)
        self.key_id = data.get("kid", "local")

    @staticmethod
    def generate(path: str, bits: int = 3072) -> LocalSigner:
        e = 65537
        while True:
            p, q = _random_prime(bits // 2), _random_prime(bits // 2)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e != 0:
                break
        n = p * q
        key = {"kty": "RSA", "kid": "local-" + hashlib.sha256(str(n).encode()).hexdigest()[:12],
               "n": format(n, "x"), "e": format(e, "x"), "d": format(pow(e, -1, phi), "x")}
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(key, fh)
        return LocalSigner(path)

    def sign(self, message: bytes) -> bytes:
        k = (self.n.bit_length() + 7) // 8
        em = int.from_bytes(pkcs1v15_encode(message, k), "big")
        return pow(em, self.d, self.n).to_bytes(k, "big")

    def public_jwk(self) -> dict:
        def enc(i: int) -> str:
            return b64url(i.to_bytes((i.bit_length() + 7) // 8, "big"))
        return {"kty": "RSA", "kid": self.key_id, "alg": "RS256", "n": enc(self.n), "e": enc(self.e)}


# ---- Azure Key Vault -----------------------------------------------------------

class KeyVaultSigner(Signer):
    def __init__(self, vault: str, key: str):
        self.vault = vault
        self.key = key
        self._jwk: Optional[dict] = None

    def _az(self, *args: str) -> dict:
        cmd = ["az", "keyvault", "key", *args, "--vault-name", self.vault, "--name", self.key,
               "--only-show-errors", "-o", "json"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise SigningError(f"az keyvault key {args[0]} failed: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def public_jwk(self) -> dict:
        if self._jwk is None:
            key = self._az("show")["key"]
            self._jwk = {"kty": "RSA", "kid": key["kid"], "alg": "RS256",
                         "n": b64url(b64decode_any(key["n"])), "e": b64url(b64decode_any(key["e"]))}
        return self._jwk

    @property
    def key_id(self) -> str:  # type: ignore[override]
        return self.public_jwk()["kid"]

    def sign(self, message: bytes) -> bytes:
        digest = base64.b64encode(hashlib.sha256(message).digest()).decode()  # az expects standard base64
        result = self._az("sign", "--algorithm", "RS256", "--digest", digest)
        return b64decode_any(result.get("signature") or result["result"])


def signer_from_uri(uri: Optional[str]) -> Optional[Signer]:
    if not uri:
        return None
    if uri.startswith("local:"):
        return LocalSigner(uri[len("local:"):])
    if uri.startswith("azkv://"):
        vault, _, key = uri[len("azkv://"):].partition("/")
        if not vault or not key:
            raise ValueError(f"expected azkv://<vault>/<key>, got {uri!r}")
        return KeyVaultSigner(vault, key)
    raise ValueError(f"unsupported signer uri {uri!r}")
