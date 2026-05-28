#!/usr/bin/env python3
"""Thin shim so the CLI works without `pip install`. Just run:
    python scripts/task_cli.py [...]
"""
import sys
from pathlib import Path

# Add scripts/ to path so `import teamwork` works without installation.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from teamwork.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
