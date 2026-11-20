"""Durable key/value storage for release state and the audit log.

``local:<dir>``                  files on disk (local runs, tests)
``azblob://<account>/<container>`` Azure Blob Storage via the ``az`` CLI,
                                 authenticated with the pipeline's OIDC login
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional


class StoreError(Exception):
    pass


class Store:
    def read_text(self, key: str) -> Optional[str]:
        raise NotImplementedError

    def write_text(self, key: str, text: str) -> None:
        raise NotImplementedError

    def read_json(self, key: str, default: Any) -> Any:
        text = self.read_text(key)
        return json.loads(text) if text else default

    def write_json(self, key: str, data: Any) -> None:
        self.write_text(key, json.dumps(data, indent=2, sort_keys=True) + "\n")


class LocalStore(Store):
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def read_text(self, key: str) -> Optional[str]:
        path = self.root / key
        return path.read_text() if path.exists() else None

    def write_text(self, key: str, text: str) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text)
        tmp.replace(path)  # atomic on POSIX


class AzureBlobStore(Store):
    def __init__(self, account: str, container: str):
        self.account = account
        self.container = container

    def _az(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [
            "az", "storage", "blob", *args,
            "--auth-mode", "login",
            "--account-name", self.account,
            "--container-name", self.container,
            "--only-show-errors",
        ]
        return subprocess.run(cmd, capture_output=True, text=True)

    def read_text(self, key: str) -> Optional[str]:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "blob"
            result = self._az("download", "--name", key, "--file", str(dest))
            if result.returncode != 0:
                if "BlobNotFound" in result.stderr or "does not exist" in result.stderr:
                    return None
                raise StoreError(f"blob download {key} failed: {result.stderr.strip()}")
            return dest.read_text()

    def write_text(self, key: str, text: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "blob"
            src.write_text(text)
            result = self._az("upload", "--name", key, "--file", str(src), "--overwrite")
            if result.returncode != 0:
                raise StoreError(f"blob upload {key} failed: {result.stderr.strip()}")


def store_from_uri(uri: str) -> Store:
    if uri.startswith("local:"):
        return LocalStore(uri[len("local:"):])
    if uri.startswith("azblob://"):
        account, _, container = uri[len("azblob://"):].partition("/")
        if not account or not container:
            raise ValueError(f"expected azblob://<account>/<container>, got {uri!r}")
        return AzureBlobStore(account, container)
    raise ValueError(f"unsupported store uri {uri!r}")
