#!/usr/bin/env python3
"""Set, replace, or clear the local installer BYOK key (development only).

The key is read with getpass, never accepted in argv, never logged, and never
printed.  It is stored encrypted in the installer DB configured by
TRUSTFORGE_BYOK_INSTALLER_DB / TRUSTFORGE_BYOK_INSTALLER_KEK_FILE.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from trustforge.byok import PROVIDERS  # noqa: E402
from trustforge.byok_store import (  # noqa: E402
    ByokStoreError,
    clear_installer_key,
    configured,
    save_installer_key,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", nargs="?", help="provider id (deepseek, openai, openrouter)")
    parser.add_argument("--clear", action="store_true", help="remove the stored installer key")
    args = parser.parse_args(argv)

    if not configured():
        print(
            "BYOK installer key store is unavailable; set TRUSTFORGE_ENV=development and the installer DB/KEK paths",
            file=sys.stderr,
        )
        return 2
    if args.clear:
        if args.provider:
            parser.error("provider must be omitted with --clear")
        try:
            clear_installer_key()
        except ByokStoreError as exc:
            print(f"could not clear installer key: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"cleared": True, "key_revealed": False}, ensure_ascii=False))
        return 0

    provider = (args.provider or "").strip().lower()
    if provider not in PROVIDERS:
        parser.error(f"provider must be one of: {', '.join(sorted(PROVIDERS))}")
    try:
        key = getpass.getpass("Provider API key (input hidden): ")
    except (EOFError, KeyboardInterrupt):
        print("aborted; nothing stored", file=sys.stderr)
        return 130
    if not key:
        print("empty key; nothing stored", file=sys.stderr)
        return 1
    try:
        save_installer_key(provider, key)
    except ByokStoreError as exc:
        print(f"could not store installer key: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"provider": provider, "stored": True, "key_revealed": False}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
