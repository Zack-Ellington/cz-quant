"""Is exactly one outcome of a mutually exclusive event guaranteed to win?

Kalshi's `mutually_exclusive` (and `collateral_return_type = MECNET`) only promise
AT MOST one YES. The sum check needs AT LEAST one YES too, and the API has no field
for that, so it's inferred from the markets:

  EXHAUSTIVE      provably covers every outcome (numeric strikes tile the line,
                  there is a leg such as "Other", or two sides and "Tie")
  GAP             numeric strikes leave part of the line uncovered
  NOT_EXHAUSTIVE  the rules say a tie or "no one" resolves every leg NO
  RISKY           party-based / "sworn in" legs, or decades-long events that may
                  never happen: an outcome outside the list is possible but unlikely
  UNKNOWN         none of the above; fall back to the market-implied 1 - sum(mid)

Buying YES on every leg is arbitrage only on EXHAUSTIVE events. Buying NO on every leg needs
only AT MOST one YES, so it pays at least as promised on the others too.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime

EXHAUSTIVE, GAP, NOT_EXHAUSTIVE, RISKY, UNKNOWN = "EXHAUSTIVE", "GAP", "NOT_EXHAUSTIVE", "RISKY", "UNKNOWN"

NUMERIC = {"less", "less_or_equal", "between", "greater", "greater_or_equal"}

# Rules text that makes every leg lose.
_NO_WINNER = [
    re.compile(r"\btie[ds]?\b[^.]*\bresolves? to no\b", re.I),
    # NFL / UFC wording: "If the game ends in a tie, the market will resolve to $0."
    re.compile(r"\b(?:tie[ds]?|draws?|no contest)\b[^.]*\bresolve[sd]? to \$0(?:\.0+)?\b", re.I),
    re.compile(r"\bif (?:no|none of)\b[^.]*\bresolves? to no\b", re.I),
    re.compile(r"\bif no (?:one|candidate|party|team|winner)\b", re.I),
]
# Legs for "something else". The whole label must say so: "Nobody Wants This" and "Draw You Out"
# are titles, and "Draw 0-0" is one score of many. A bare "Nobody" is a film.
_OTHER = re.compile(r"(?:any )?(?:other|another)(?: (?:one|person|candidate|team|player|company|country|party|office|process))?"
                    r"|others|(?:the )?field", re.I)
# Neither side wins. With at most two sides named, this covers the rest. In a longer list it does
# not: of 381 settled award events with a "Tie" leg (Jul-Dec 2026), 11 were won by an unlisted name.
_NO_SIDE = re.compile(r"(?:tie|draw)(?: (?:1st|2nd) half|/(?:tie|draw|no contest|co-winners?))?|neither(?: team)?"
                      r"|no (?:team|winner|score|touchdowns?|goals?)", re.I)
# Nothing happens at all. Says nothing about a name that is missing from the list.
_NO_ONE = re.compile(r"(?:none(?: of (?:these|the above))?|no (?:one|player|candidate|model|company|country|fighter|driver|club|nominee))"
                     r"(?: before .+)?", re.I)
# A deadline means the event can end with no one qualifying ("first to hit X before Jan 1").
_DEADLINE = re.compile(r"\b(?:before|by|prior to)\s+(?:the end of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|\d{1,2}/|\d{4})", re.I)
# Legs that pay on a party or on someone being sworn in: a third party or vacancy loses them all.
_PARTY = re.compile(r"\b(?:representative|member) of the \w+ part(?:y|ies)\b|\bsworn in\b|\bwins the [\w ]*(?:house|senate|chamber)\b", re.I)
LONG_DATED_YEARS = 5
# Combat sports can end in a draw or no contest; boxing rules don't always say so.
_COMBAT = re.compile(r"BOXING|UFC|MMA|PFL|BELLATOR|BKFC|ONEFC", re.I)
# "First to ..." markets end with no winner if nobody does it.
_FIRST = re.compile(r"\bfirst (?:\w+ ){0,3}(?:to|that|who) (?:hit|reach|score|win|announce|launch|be|become|cross|pass|top)\b"
                    r"|\bfirst (?:touchdown|goal|basket|score|scorer|td)\b", re.I)
# Candidate lists: write-ins, withdrawals and cancelled races can leave every listed name losing.
_CANDIDATES = re.compile(r"\b(?:wins?|winner of) the [\w ,.'()-]*(?:election|primary|race|runoff|nomination|caucus)\b"
                         r"|\belected\b|\b(?:mayor|governor|nominee|candidate)\b", re.I)
CANDIDATE_REASON = "candidate list: trade only if approved"


def _num(x):
    return None if x in (None, "") else float(x)


def _resolution(values):
    """Smallest unit the strikes are quoted in (1 for integers, 0.1 for one decimal, ...)."""
    decimals = 0
    for v in values:
        s = repr(float(v)).rstrip("0").rstrip(".")
        if "." in s:
            decimals = max(decimals, len(s.split(".")[1]))
    return 10.0 ** -decimals


def numeric_coverage(markets) -> bool:
    """True if the markets' [floor, cap] intervals tile the whole real line.

    `between` is inclusive at both ends, and outcomes are assumed to be reported at
    the strikes' own resolution, so "70-71" followed by "72-73" leaves no gap.
    """
    ivs = []
    for m in markets:
        st, lo, hi = m.get("strike_type"), _num(m.get("floor_strike")), _num(m.get("cap_strike"))
        if st in ("less", "less_or_equal"):
            ivs.append((-math.inf, hi))
        elif st in ("greater", "greater_or_equal"):
            ivs.append((lo, math.inf))
        elif st == "between":
            ivs.append((lo, hi))
        if None in ivs[-1]:
            return False
    if not ivs:
        return False
    step = _resolution([v for iv in ivs for v in iv if math.isfinite(v)])
    ivs.sort()
    if ivs[0][0] != -math.inf:
        return False
    reach = ivs[0][1]
    for lo, hi in ivs[1:]:
        if lo - reach > step + 1e-9:
            return False
        reach = max(reach, hi)
    return reach == math.inf


def classify(event: dict, now: datetime | None = None) -> tuple[str, str]:
    """Returns (class, reason) for an event with nested markets."""
    markets = [m for m in event.get("markets") or [] if m.get("result") != "no"]
    if not markets:
        return UNKNOWN, "no markets"
    types = {m.get("strike_type") for m in markets}

    if types <= NUMERIC:
        return (EXHAUSTIVE, "numeric strikes cover every value") if numeric_coverage(markets) else (GAP, "numeric strikes leave a gap")

    # A listed "Tie" / "Other" leg wins whenever the named legs don't, so check it
    # before the rules text (which often describes exactly that leg).
    rules = " ".join(f"{m.get('rules_primary') or ''} {m.get('rules_secondary') or ''}" for m in markets[:3])
    # Every market's label, resolved ones included: a "Tie" leg that already settled NO
    # still means the event had a leg for that outcome.
    labels = [(m.get("yes_sub_title") or "").strip() for m in event.get("markets") or []]
    other = [l for l in labels if _OTHER.fullmatch(l)]
    no_side = [l for l in labels if _NO_SIDE.fullmatch(l)]
    no_one = [l for l in labels if _NO_ONE.fullmatch(l)]
    covers_none = bool(no_side or no_one)
    tickers = f"{event.get('series_ticker') or ''} {event.get('event_ticker') or ''}"
    if _COMBAT.search(tickers) and not covers_none:
        return NOT_EXHAUSTIVE, "combat sport with no Draw leg: a draw or no contest loses every leg"
    title = event.get("title") or ""
    if (_FIRST.search(title) or _FIRST.search(rules)) and not covers_none:
        return RISKY, "'first to' market with no 'None' leg: nobody may do it"
    if other:
        if not covers_none and _DEADLINE.search(rules):
            return RISKY, f"'{other[0]}' covers unlisted names, but the deadline means no one may qualify"
        return EXHAUSTIVE, f"catch-all leg '{other[0]}'"
    if no_side and len(labels) - len(no_side) - len(no_one) <= 2:
        return EXHAUSTIVE, f"two sides and '{no_side[0]}'"
    if covers_none:
        return UNKNOWN, f"'{(no_side + no_one)[0]}' does not cover a name missing from the list"

    for pat in _NO_WINNER:
        match = pat.search(rules)
        if match:
            return NOT_EXHAUSTIVE, "rules: " + match.group(0)[:80]

    if _PARTY.search(rules):
        return RISKY, "party or sworn-in legs: a third party or vacancy loses every leg"

    now = now or datetime.now(UTC)
    exp = max((m.get("latest_expiration_time") or m.get("close_time") or "" for m in markets), default="")
    if exp:
        years = (datetime.fromisoformat(exp.replace("Z", "+00:00")) - now).days / 365
        if years > LONG_DATED_YEARS:
            return RISKY, f"settles in {years:.0f} years: the event may never happen"

    if _CANDIDATES.search(rules) or _CANDIDATES.search(title):
        return UNKNOWN, CANDIDATE_REASON
    return UNKNOWN, "no structural signal"
