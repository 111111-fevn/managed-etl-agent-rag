"""Initialize a local .env file with cryptographically random development secrets.

Never overwrites an existing .env unless --force is specified, and never prints secrets to stdout.
"""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import re
import secrets


def _generate_replacements() -> dict[str, str]:
    ed25519_seed = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    # Standard Base64 (not urlsafe) required by etl-control-plane managed_secrets.py validate=True
    aes_master_key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    return {
        "replace-with-random-etl-pg-password": secrets.token_hex(24),
        "replace-with-random-etl-redis-password": secrets.token_hex(24),
        "replace-with-32-byte-base64-ed25519-key": ed25519_seed,
        "replace-with-32-byte-base64-secret-master-key": aes_master_key,
        "replace-with-fernet-master-key": aes_master_key,
        "replace-with-random-rag-pg-password": secrets.token_hex(24),
        "replace-with-random-jwt-secret-at-least-32-chars": secrets.token_urlsafe(48),
        "replace-with-random-service-token-at-least-32-chars": secrets.token_urlsafe(48),
        "replace-with-random-langfuse-pg-password": secrets.token_hex(24),
        "replace-with-random-nextauth-secret": secrets.token_urlsafe(32),
        "replace-with-random-langfuse-salt": secrets.token_urlsafe(24),
    }


def _ensure_runtime_files(repo_root: Path) -> None:
    connectors_dir = repo_root / ".runtime" / "etl" / "connectors"
    connectors_dir.mkdir(parents=True, exist_ok=True)
    resources_file = connectors_dir / "resources.json"
    if not resources_file.exists():
        resources_file.write_text("{}\n", encoding="utf-8")
    (repo_root / ".runtime" / "fusion").mkdir(parents=True, exist_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize local .env with random non-committed secrets.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing .env")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    example_path = repo_root / ".env.example"
    env_path = repo_root / ".env"

    _ensure_runtime_files(repo_root)

    if env_path.exists() and not args.force:
        print(f"[SKIP] {env_path} already exists (use --force to regenerate).")
        return 0

    content = example_path.read_text(encoding="utf-8")
    for placeholder, value in _generate_replacements().items():
        content = content.replace(placeholder, value)

    unreplaced = re.findall(r"replace-with-[A-Za-z0-9_-]+", content)
    if unreplaced:
        raise RuntimeError(f"Unreplaced secret placeholders remaining in .env: {sorted(set(unreplaced))}")

    env_path.write_text(content, encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    print(f"[OK] Generated local secrets in {env_path} (ignored by .gitignore; values not printed).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
