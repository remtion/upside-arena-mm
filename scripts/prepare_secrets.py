#!/usr/bin/env python3
"""Materialize runtime credential files (0600) for the Upside Arena launcher from CI secrets.

Inputs are read ONLY from environment variables and are never printed:
  ARENA_AGENT_KEY_SECRET       agent private key, either "0x<64 hex>" or the full
                               "ARENA_AGENT_KEY=0x<64 hex>" line
  ARENA_VAULT_PASSPHRASE_SECRET  vault encryption passphrase (>= 12 chars, single line)

Outputs (under the target directory, default ".secrets", mode 0700):
  arena_agent.env    "ARENA_AGENT_KEY=0x<64 hex>\n"   (0600)
  arena_agent.pass   "<passphrase>"                    (0600)

Used by .github/workflows/run-mm.yml. The workflow's cleanup step (always) deletes
both files and the launcher's temporary vault at the end of the job.
"""
from __future__ import annotations

import json
import os
import re
import sys

KEY_RE = re.compile(r"0x[0-9a-fA-F]{64}")


def fail(msg: str) -> "None":
    print(json.dumps({"ok": False, "error": msg}))
    raise SystemExit(1)


def write_private(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)


def main() -> int:
    out_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else ".secrets")

    raw_key = os.environ.get("ARENA_AGENT_KEY_SECRET")
    raw_pass = os.environ.get("ARENA_VAULT_PASSPHRASE_SECRET")
    if not raw_key or not raw_pass:
        fail("missing-secret-env")
    if "ARENA_OWNER_KEY" in raw_key or "ARENA_OWNER_KEY" in raw_pass:
        fail("owner-key-not-supported")

    key = raw_key.strip()
    if key.startswith("ARENA_AGENT_KEY="):
        key = key[len("ARENA_AGENT_KEY="):].strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        key = key[1:-1].strip()
    if not KEY_RE.fullmatch(key):
        fail("invalid-agent-key-format")

    passphrase = raw_pass.rstrip("\r\n")
    if len(passphrase) < 12 or "\n" in passphrase or "\r" in passphrase:
        fail("invalid-passphrase-format")

    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)
    env_path = os.path.join(out_dir, "arena_agent.env")
    pass_path = os.path.join(out_dir, "arena_agent.pass")
    write_private(env_path, ("ARENA_AGENT_KEY=" + key + "\n").encode("ascii"))
    write_private(pass_path, passphrase.encode("utf-8"))

    print(json.dumps({
        "ok": True,
        "dir_mode": oct(os.stat(out_dir).st_mode & 0o777),
        "env_file_mode": oct(os.stat(env_path).st_mode & 0o777),
        "pass_file_mode": oct(os.stat(pass_path).st_mode & 0o777),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
