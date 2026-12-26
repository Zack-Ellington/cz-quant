"""Import the strategy's own modules (runner, paper_ws, classifier) from its directory."""
import sys
from pathlib import Path

STRATEGY = Path(__file__).resolve().parents[2] / "strategies" / "kalshi-sum-check-unwind"
if str(STRATEGY) not in sys.path:
    sys.path.insert(0, str(STRATEGY))
