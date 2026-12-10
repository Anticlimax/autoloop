"""Retention references for the pnpm store of a published T3 release."""

import hashlib
import json
import re
from pathlib import Path

from ...contracts import FULL_OID

DEPENDENCY_REFERENCE = "AUTOOLOOP_T3_DEPENDENCIES.json"
PNPM_STORE = Path("node_modules/.pnpm")


def read_reference(release):
    path = release / DEPENDENCY_REFERENCE
    if path.is_symlink():
        raise ValueError(f"invalid T3 dependency registration: {path}")
    if not path.exists():
        return None
    ref = json.loads(path.read_text())
    if (not isinstance(ref, dict) or set(ref) != {"commit", "device", "inode", "lock_sha256"}
            or not isinstance(ref["commit"], str) or not FULL_OID.fullmatch(ref["commit"])
            or any(type(ref[key]) is not int for key in ("device", "inode"))
            or not isinstance(ref["lock_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", ref["lock_sha256"])):
        raise ValueError(f"invalid T3 dependency registration: {path}")
    return ref


def dependency_provider(releases, release, ref=None):
    """Resolve one retained, concrete provider. References never form chains."""
    if ref is None:
        ref = read_reference(release)
    provider = releases / ref["commit"] if ref is not None else release
    store = provider / PNPM_STORE
    marker = provider / "AUTOOLOOP_RELEASE"
    lock = store / "lock.yaml"
    if (provider.parent != releases or not FULL_OID.fullmatch(provider.name)
            or store.resolve(strict=True) != store or not store.is_dir()
            or marker.is_symlink() or marker.read_text().strip() != provider.name
            or lock.is_symlink() or not lock.is_file()):
        raise ValueError("T3 dependency provider is not a concrete published store")
    identity = store.stat()
    with lock.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    observed = {"commit": provider.name, "device": identity.st_dev,
                "inode": identity.st_ino, "lock_sha256": digest}
    if ref is not None and (ref != observed or not (release / PNPM_STORE).is_symlink()
                            or (release / PNPM_STORE).resolve(strict=True) != store):
        raise ValueError("T3 dependency reference no longer matches its registered store")
    return store, observed
