"""Security helpers: keep secrets out of output and out of git, and fingerprint data.

Rules the codebase follows:
- API keys only ever come from environment variables (or a proxy that injects
  them). They are never read from config files, written to disk, logged, or
  included in error messages.
- Files the bot writes (reports, journals, downloaded data) are private to the
  user (0600 files in 0700 folders).
"""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from pathlib import Path

SECRET_ENV_VARS = ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")

# Patterns that look like real credentials. Alpaca key IDs start PK (paper),
# AK (live) or CK, followed by 16+ upper-case letters/digits.
SECRET_PATTERNS = [
    ("alpaca key id", re.compile(r"\b[PAC]K[A-Z0-9]{16,}\b")),
    ("assigned secret", re.compile(
        r"(?i)(secret|api[_-]?key|token|password)\w*\s*[=:]\s*['\"]?(?!your-|<|\$\{)[A-Za-z0-9/+_\-]{20,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


def secret_values() -> list[str]:
    """Current secret values from the environment (never returned to callers' output)."""
    return [v for v in (os.environ.get(n) for n in SECRET_ENV_VARS) if v and len(v) >= 8]


def redact(text: str, extra: Iterable[str | None] = ()) -> str:
    """Replace any known secret value appearing in `text`."""
    for value in [*secret_values(), *(e for e in extra if e and len(e) >= 8)]:
        text = text.replace(value, "[REDACTED]")
    return text


def scan_text(text: str) -> list[str]:
    return [name for name, pat in SECRET_PATTERNS if pat.search(text)]


def scan_files(paths: Iterable[Path]) -> dict[str, list[str]]:
    """Return {path: [finding, ...]} for files that look like they contain secrets."""
    found = {}
    for p in paths:
        try:
            text = p.read_text(errors="ignore")
        except (OSError, UnicodeDecodeError):
            continue
        hits = scan_text(text)
        if hits:
            found[str(p)] = hits
    return found


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def private_dir(path: str | Path) -> Path:
    """Create a folder only the current user can read."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def make_private(path: str | Path) -> None:
    os.chmod(path, 0o600)


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: str) -> str:
    """Neutralise spreadsheet formula injection in a text cell."""
    return "'" + value if value.startswith(_FORMULA_START) else value


def tracked_files(root: Path) -> list[Path]:
    """Files git would commit (tracked + staged + untracked-but-not-ignored)."""
    import subprocess
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=root, capture_output=True, text=True, check=True).stdout
        return [root / line for line in out.splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]


def main() -> int:
    """`python -m tradingfirm.security`: exit 1 if anything that would be committed looks like a secret."""
    root = Path.cwd()
    found = scan_files(p for p in tracked_files(root) if p.is_file())
    for path, hits in found.items():
        print(f"POSSIBLE SECRET in {Path(path).relative_to(root)}: {', '.join(hits)}")
    if found:
        print("Commit blocked. Remove the secret (and rotate the key if it was ever pushed).")
        return 1
    print("Secret scan: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
