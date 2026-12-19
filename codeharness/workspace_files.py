"""File rules shared by workspace tools and the container executor."""

import hashlib
from pathlib import Path


class ToolError(RuntimeError):
    pass


HIDDEN = {".git", ".venv", "venv", ".idea", ".codeharness", ".ssh", ".aws", "node_modules", "__pycache__"}
PRIVATE_FILENAMES = {".netrc", ".pypirc", ".npmrc", ".git-credentials"}


def protected(name: str) -> bool:
    name = name.casefold()
    return (name in HIDDEN or name in PRIVATE_FILENAMES or
            name.startswith((".env", "id_rsa", "id_ed25519", ".codeharness-patch-"))
            or name.endswith((".pem", ".key", ".p12")))


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
