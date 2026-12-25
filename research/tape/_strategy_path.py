"""Puts the sum-check strategy directory on sys.path, so its feed is reused, not copied."""

import os
import sys

STRATEGY_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "..", "..", "strategies", "kalshi-sum-check-unwind"))
if STRATEGY_DIR not in sys.path:
    sys.path.insert(0, STRATEGY_DIR)
