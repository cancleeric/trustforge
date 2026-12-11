#!/usr/bin/env python3
"""Cloud Run Job v2 entrypoint for delayed outcomes (#1115).

gcloud v2 Jobs cannot mount secrets at file paths and split ``--args`` on
delimiters without honoring quotes.  When ``TRUSTFORGE_DB_PASSWORD`` is
injected via ``--set-secrets``, materialize it into a ``0600`` tmpfs file,
remove it from the environment, and ``exec`` the one-shot runner so neither
argv nor the running process environment retains the plaintext password.
"""
from __future__ import annotations

import os
import sys


def main() -> None:
    password = os.environ.pop("TRUSTFORGE_DB_PASSWORD", None)
    if password:
        if "\x00" in password or "\n" in password or "\r" in password:
            raise SystemExit(2)
        path = f"/tmp/.tf-db-pw-{os.getpid()}"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, password.encode("utf-8") + b"\n")
        finally:
            os.close(fd)
        os.environ["TRUSTFORGE_DATABASE_PASSWORD_FILE"] = path
    os.execv(
        sys.executable,
        [sys.executable, "scripts/run_delayed_outcomes.py", *sys.argv[1:]],
    )


if __name__ == "__main__":
    main()
