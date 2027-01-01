"""The app's own update: the newest APK, and who may publish one.

Phones ask for the newest version and fetch the file from here, so nobody has to pass an APK
around. A new file is taken only with a signature made by the release key; its public half is
in the settings, the private half never leaves the machine that builds the app. The file lies
next to the uploads, so it survives a restart and is the same for every replica.
"""
import base64
import hashlib
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

EMPTY = {"version_code": 0, "sha256": "", "size": 0}


def _folder(upload_dir: Path) -> Path:
    return upload_dir / "_app"


def apk_path(upload_dir: Path) -> Path:
    return _folder(upload_dir) / "release.apk"


def current(upload_dir: Path) -> dict:
    try:
        info = json.loads((_folder(upload_dir) / "release.json").read_text())
        return {key: info[key] for key in EMPTY}
    except (OSError, ValueError, KeyError):
        return dict(EMPTY)


def statement(version_code: int, sha256: str) -> bytes:
    """What the release key signs: this file is that version."""
    return f"fof-release:{version_code}:{sha256}".encode()


def signed(public_key: str, version_code: int, sha256: str, signature: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), statement(version_code, sha256))
        return True
    except (InvalidSignature, ValueError):
        return False


def store(upload_dir: Path, content: bytes, version_code: int) -> dict:
    """The file first, then the note that names it: a phone never reads a half-written one."""
    folder = _folder(upload_dir)
    folder.mkdir(parents=True, exist_ok=True)
    info = {"version_code": version_code, "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content)}
    for name, data in (("release.apk", content), ("release.json", json.dumps(info).encode())):
        part = folder / (name + ".part")
        part.write_bytes(data)
        os.replace(part, folder / name)
    return info
