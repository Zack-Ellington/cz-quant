"""Must a listed outcome win, so that YES on every leg is sure to pay?

The study's own rule, kept apart from the strategy's classifier so the grid can be run on either.
It mirrors what the strategy does since PR 94: a YES basket needs proof, or a series whose rules
were read and leave no result out. NO on every leg pays whenever at most one outcome wins.
"""

from __future__ import annotations

import re
from typing import Any

# Daily change in a state's gas price, and central bank decisions as hold, cut or hike by size.
APPROVED = ("KXAAAGASCD", "KXCBD")
# The whole label must match: "Nobody Wants This" is a show and "Draw 0-0" one score of many.
OTHER = re.compile(r"((any )?(other|another)( (one|person|candidate|team|player|company|country|party|office|process))?|others|(the )?field)", re.I)
NEITHER = re.compile(r"((tie|draw)( (1st|2nd) half|/(tie|draw|no contest|co-winners?))?|neither( team)?|no (team|winner|score|touchdowns?|goals?))", re.I)


def listed(event: dict[str, Any], *, numeric: bool) -> bool:
    """Numeric strikes cover every value, a leg stands for the rest, or two sides can also tie."""
    if numeric or event["event_ticker"].startswith(APPROVED):
        return True
    labels = [(m.get("yes_sub_title") or "").strip() for m in event["markets"]]
    ties = sum(bool(NEITHER.fullmatch(x)) for x in labels)
    return any(OTHER.fullmatch(x) for x in labels) or (ties > 0 and len(labels) - ties <= 2)
