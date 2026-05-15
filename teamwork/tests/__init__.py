"""Make `tests/` a package so conftest.py is picked up reliably."""
import sys
from pathlib import Path

# Add scripts/ to sys.path so `import teamwork` works in tests.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
