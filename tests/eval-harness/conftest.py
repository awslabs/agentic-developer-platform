"""Makes harness.py, scorer.py, cost.py, datasets/ and arms/ importable regardless of pytest's rootdir."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
