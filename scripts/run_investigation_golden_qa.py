#!/usr/bin/env python3
"""Offline Investigation Mode I7 golden-set QA entry point (#1464).

Usage:
    PYTHONPATH=src:. .venv/bin/python scripts/run_investigation_golden_qa.py \
        --out out/investigation-golden-qa
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from trustforge.investigation_golden_qa import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
