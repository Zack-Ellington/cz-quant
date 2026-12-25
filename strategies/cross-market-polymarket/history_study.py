"""Historical cross-venue gaps between Polymarket US and Kalshi, from public minute data.

For each matched pair of binary markets (same outcome on both venues) it rebuilds both
books' best bid and ask minute by minute and records every stretch where buying YES on
one venue and NO on the other cost less than $1 after both venues' taker fees.

Data (public, no keys):
  Polymarket US  /v1/price-history (fidelity 1): longPrice = YES ask, shortPrice = NO ask
                 (1 - YES bid), stored about once a minute.
  Kalshi         one-minute candlesticks: yes_bid / yes_ask close per minute that had
                 activity, carried forward; settled markets older than the historical
                 cutoff come from /historical.

Limits: top of book only (no depth history), one-minute resolution (gaps shorter than a
minute are missed or shown as one minute), and both series are sampled at minute ends,
so a gap is the two venues' quotes at the same minute, not a fill. Windows stop at the
event's start (game start, Fed decision, data release): after that one venue can be
halted while the other moves, which looks like a gap but cannot be traded.

  python history_study.py pairs   --out DIR   # match markets across venues
  python history_study.py fetch   --out DIR   # download minute data (cached, resumable)
  python history_study.py analyze --out DIR   # episodes.csv and summary.json
"""
from __future__ import annotations

import argparse
import bisect
import concurrent.futures as cf
import csv
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PM = "https://gateway.polymarket.us"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
SINCE = datetime(2025, 12, 9, tzinfo=UTC)
UNTIL = datetime(2026, 12, 9, tzinfo=UTC)
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
KALSHI_TAKER = 0.07
PREGAME_HOURS = 48
MAX_SPREAD = 0.10  # wider books are treated as empty
MIN_SPREAD = 0.0005  # a locked (zero-width) quote is a display glitch; sports books tick at 0.001
LISTING_SKIP = 3600  # seconds after Polymarket US's first observation: opening placeholder quotes
HEALTHY_MINUTES = 5  # Polymarket US minutes in a row with a sane spread before a quote counts


# -- HTTP ------------------------------------------------------------------------------

class Limiter:
    def __init__(self, per_second: float):
        self.gap, self.lock, self.next = 1 / per_second, threading.Lock(), 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next - now
            self.next = max(now, self.next) + self.gap
        if delay > 0:
            time.sleep(delay)


LIMITS = {PM: Limiter(15), KALSHI: Limiter(12)}


def get(base: str, path: str, params: dict | list | None = None) -> Any:
    url = base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    if not url.startswith("https://"):
        raise ValueError(f"refusing non-https URL {url}")
    for attempt in range(6):
        LIMITS[base].wait()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "research", "Accept": "application/json"})  # noqa: S310 -- https only, checked above
            with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 -- https only, checked above
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2 ** attempt)
    raise RuntimeError(f"giving up on {url}")


def ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def at(value: str) -> datetime:
    """ts() for a time that must be present."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# -- catalogs --------------------------------------------------------------------------

def pm_events(out: Path) -> list[dict]:
    path = out / "pm_events.json"
    if path.exists():
        return json.loads(path.read_text())
    events: dict[str, dict] = {}
    for closed in ("true", "false"):
        offset = 0
        while True:
            rows = get(PM, "/v1/events", {"closed": closed, "limit": 100, "offset": offset}).get("events") or []
            if not rows:
                break
            for e in rows:
                events[e["id"]] = e
            offset += 100
    data = list(events.values())
    path.write_text(json.dumps(data))
    return data


def kalshi_markets(out: Path, series: str) -> list[dict]:
    """Every market of a series: the historical archive plus the live API's settled/open ones."""
    path = out / "kalshi" / f"{series}.json"
    if path.exists():
        return json.loads(path.read_text())
    seen: dict[str, dict] = {}
    for base_path, params in (("/historical/markets", {}), ("/markets", {"status": "settled"}),
                              ("/markets", {"status": "closed"}), ("/markets", {"status": "open"})):
        cursor = None
        while True:
            page = get(KALSHI, base_path, {"series_ticker": series, "limit": 1000, **params,
                                           **({"cursor": cursor} if cursor else {})})
            for m in page.get("markets") or []:
                m["_historical"] = base_path.startswith("/historical")
                seen.setdefault(m["ticker"], m)
            cursor = page.get("cursor")
            if not cursor:
                break
    data = list(seen.values())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return data


_FEE_MULTIPLIERS: dict[str, float] = {}


def kalshi_fee_multiplier(out: Path, series: str, cache: dict[str, float] = _FEE_MULTIPLIERS) -> float:
    if series not in cache:
        s = get(KALSHI, f"/series/{series}").get("series") or {}
        cache[series] = float(s.get("fee_multiplier") or 1)
    return cache[series]


# -- pairing ---------------------------------------------------------------------------

def pair(kind: str, label: str, pm_market: dict, k: dict, start: datetime, end: datetime,
         settle: datetime, series: str, out: Path) -> dict | None:
    # createdAt is unreliable (records were re-created after a migration); startDate is the listing.
    opened = max(filter(None, [SINCE, ts(pm_market.get("startDate")), ts(k.get("open_time"))]))
    start = max(start, opened)
    end = min(filter(None, [end, ts(k.get("close_time")), UNTIL]))
    if end <= start:
        return None
    return {"kind": kind, "label": label, "pm_slug": pm_market["slug"],
            "pm_fee": float(pm_market.get("feeCoefficient") or 0), "k_ticker": k["ticker"], "k_series": series,
            "k_fee": KALSHI_TAKER * kalshi_fee_multiplier(out, series), "k_historical": bool(k.get("_historical")),
            "start": start.isoformat(), "end": end.isoformat(), "settle": settle.isoformat(),
            "pm_result": None, "k_result": k.get("result")}


def by_event(markets: Iterable[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for m in markets:
        grouped.setdefault(m["event_ticker"], []).append(m)
    return grouped


FED = {"no change": "H0", "25 bps increase": "H25", "25 bps decrease": "C25",
       "50+ bps increase": "H26", "50+ bps decrease": "C26",
       # older events used Kalshi-style names
       "fed maintains rate": "H0", "maintains rate": "H0", "hike 25bps": "H25", "cut 25bps": "C25",
       "cut exactly 25bps": "C25", "hike >25bps": "H26", "hike > 25bps": "H26", "cut >25bps": "C26", "cut > 25bps": "C26"}


def fed_pairs(events: list[dict], out: Path) -> list[dict]:
    kalshi = by_event(kalshi_markets(out, "KXFEDDECISION"))
    pairs = []
    for e in events:
        m = re.fullmatch(r"usfed-fomc-(\d{4})-(\d\d)-(\d\d)", e["slug"])
        if not m:
            continue
        year, month = int(m[1]), int(m[2])
        k_event = f"KXFEDDECISION-{year % 100:02d}{MONTHS[month - 1].upper()}"
        k_by_suffix = {x["ticker"].rsplit("-", 1)[-1]: x for x in kalshi.get(k_event, [])}
        for pm_market in e.get("markets") or []:
            suffix = FED.get((pm_market.get("title") or "").strip().lower())
            k = k_by_suffix.get(suffix or "")
            # Polymarket US's gameStartTime is the listing time on older events; Kalshi closes at the decision.
            decision = ts(k.get("close_time")) if k else None
            if not k or not decision:
                continue
            p = pair("fed", f"{e['title']} {year}: {pm_market['title']}", pm_market, k, SINCE,
                     decision - timedelta(minutes=1), decision, "KXFEDDECISION", out)
            pairs.append(p) if p else None
    return pairs


CPI = {"uscpi": ("KXCPI", "mom"), "uscpicore": ("KXCPICORE", "mom")}
CPI_SERIES = {("uscpi", "mom"): "KXCPI", ("uscpicore", "mom"): "KXCPICORE",
              ("uscpi", "yoy"): "KXCPIYOY", ("uscpicore", "yoy"): "KXCPICOREYOY"}


def strike(text: str) -> str | None:
    m = re.search(r"(above|below)\s*(-?\d+(?:\.\d+)?)", text or "", re.I)
    return f"{m[1].lower()} {float(m[2]):.2f}" if m else None


def cpi_pairs(events: list[dict], out: Path) -> list[dict]:
    pairs = []
    for e in events:
        m = re.fullmatch(r"(uscpi|uscpicore)-([a-z]{3})-(mom|yoy)-(\d{4})-(\d\d)-(\d\d)", e["slug"])
        if not m:
            continue
        series = CPI_SERIES[(m[1], m[3])]
        month = MONTHS.index(m[2]) + 1
        year = int(m[4]) - (1 if month == 12 and int(m[5]) == 1 else 0)
        kalshi = by_event(kalshi_markets(out, series))
        k_by_strike = {strike(x.get("yes_sub_title") or ""): x for x in kalshi.get(f"{series}-{year % 100:02d}{m[2].upper()}", [])}
        for pm_market in e.get("markets") or []:
            k = k_by_strike.get(strike(pm_market.get("title") or ""))
            release = ts(k.get("close_time")) if k else None  # Kalshi closes at the release
            if not k or not release:
                continue
            p = pair("cpi", f"{e['title']} {year}: {pm_market['title']}", pm_market, k, SINCE,
                     release - timedelta(minutes=1), release, series, out)
            pairs.append(p) if p else None
    return pairs


JOBS = [(re.compile(r"jobs numbers in (\w+) (\d{4})", re.I), "KXPAYROLLS"),
        (re.compile(r"^(\w+) unemployment rate", re.I), "KXU3")]


def number(text: str) -> float | None:
    m = re.search(r"(-?\d[\d,]*(?:\.\d+)?)\s*(k|%)?", text or "", re.I)
    if not m:
        return None
    value = float(m[1].replace(",", ""))
    return value * 1000 if (m[2] or "").lower() == "k" else value


def jobs_pairs(events: list[dict], out: Path) -> list[dict]:
    pairs = []
    for e in events:
        for pattern, series in JOBS:
            m = pattern.search(e["title"])
            if not m:
                continue
            month = MONTHS.index(m[1][:3].lower()) + 1
            release = ts(e.get("startTime")) or ts((e.get("markets") or [{}])[0].get("gameStartTime"))
            if not release:
                continue
            year = int(m[2]) if series == "KXPAYROLLS" else release.year - (1 if month == 12 and release.month == 1 else 0)
            kalshi = by_event(kalshi_markets(out, series)).get(f"{series}-{year % 100:02d}{MONTHS[month - 1].upper()}", [])
            for pm_market in e.get("markets") or []:
                want = (strike(pm_market.get("title") or ""), number(pm_market.get("title") or ""))
                for k in kalshi:
                    got = number(k.get("yes_sub_title") or "")
                    if want[1] is not None and got is not None and abs(got - want[1]) < 1e-9 and \
                            ("below" in (want[0] or "")) == ("below" in (k.get("yes_sub_title") or "").lower()):
                        start = ts(k.get("close_time")) or release  # Kalshi closes at the release
                        p = pair("jobs", f"{e['title']}: {pm_market['title']}", pm_market, k, SINCE,
                                 start - timedelta(minutes=1), start, series, out)
                        pairs.append(p) if p else None
                        break
    return pairs


GAMES = {"nfl": "KXNFLGAME", "nba": "KXNBAGAME", "nhl": "KXNHLGAME", "mlb": "KXMLBGAME"}


def game_pairs(events: list[dict], out: Path, leagues: Iterable[str]) -> list[dict]:
    pairs = []
    for league in leagues:
        series = GAMES[league]
        kalshi = by_event(kalshi_markets(out, series))
        index: dict[str, list[list[dict]]] = {}
        for ev, ms in kalshi.items():
            m = re.match(rf"{series}-(\d\d)([A-Z]{{3}})(\d\d)", ev)
            if m and len(ms) == 2:
                day = f"20{m[1]}-{MONTHS.index(m[2].lower()) + 1:02d}-{m[3]}"
                index.setdefault(day, []).append(ms)
        for e in events:
            if not re.fullmatch(rf"aec-{league}-[a-z0-9]+-[a-z0-9]+-\d{{4}}-\d\d-\d\d", e["slug"]):
                continue
            start = ts(e.get("startTime"))
            game = next((x for x in e.get("markets") or [] if x.get("slug") == e["slug"]), None)
            if not start or not game or start < SINCE or start > UNTIL:
                continue
            sides = game.get("marketSides") or []
            yes_team = next((s.get("team") or {} for s in sides if s.get("long")), {})
            other = next((s.get("team") or {} for s in sides if not s.get("long")), {})
            if not yes_team or not other:
                continue
            local = (start - timedelta(hours=5)).date()
            candidates = [ms for d in {local.isoformat(), (local + timedelta(days=1)).isoformat(),
                                       (local - timedelta(days=1)).isoformat()} for ms in index.get(d, [])]

            def named(k: dict, team: dict) -> bool:
                sub = (k.get("yes_sub_title") or "").lower().rstrip(".")
                name = (team.get("name") or "").lower()
                return bool(sub) and (name.startswith(sub) or sub in name or
                                      (team.get("abbreviation") or "").upper() == k["ticker"].rsplit("-", 1)[-1])
            for ms in candidates:
                k_yes = next((k for k in ms if named(k, yes_team)), None)
                k_no = next((k for k in ms if named(k, other)), None)
                if k_yes and k_no and k_yes is not k_no:
                    p = pair(f"{league}_game", f"{e['title']} {start.date()}: {yes_team.get('alias')}", game, k_yes,
                             start - timedelta(hours=PREGAME_HOURS), start - timedelta(minutes=1),
                             start + timedelta(hours=3), series, out)
                    pairs.append(p) if p else None
                    break
    return pairs


def futures_pairs(events: list[dict], out: Path) -> list[dict]:
    """Championship futures. Polymarket US's past seasons are not retrievable by slug, so
    these are the open 2027 seasons, studied over their history so far."""
    pairs = []
    for e in events:
        m = re.fullmatch(r"(nfl-champ|nba-champ|nhl-champ|mlb-ws)-(\d{4})-\d\d-\d\d-w", e["slug"])
        if not m:
            continue
        series = FUTURES[m[1]]
        kalshi = [x for x in kalshi_markets(out, series) if x["event_ticker"] == f"{series}-{int(m[2]) % 100:02d}"]
        settle = ts(e.get("endDate"))
        for pm_market in e.get("markets") or []:
            team = (pm_market.get("title") or "").strip().lower()
            exact = [x for x in kalshi if (x.get("yes_sub_title") or "").strip().lower() == team]
            loose = [x for x in kalshi if (x.get("yes_sub_title") or "").strip().lower().startswith(team)
                     or team.startswith((x.get("yes_sub_title") or "").strip().lower() or "~")]
            match = exact if len(exact) == 1 else loose
            if len(match) != 1 or not settle:
                continue  # ambiguous (e.g. two Los Angeles teams): skip rather than guess
            k = match[0]
            p = pair("sports_future", f"{e['title']}: {pm_market['title']}", pm_market, k, SINCE,
                     min(settle, ts(k.get("close_time")) or settle) - timedelta(minutes=1), settle, series, out)
            pairs.append(p) if p else None
    return pairs


FUTURES = {"nfl-champ": "KXSB", "nba-champ": "KXNBA", "nhl-champ": "KXNHL", "mlb-ws": "KXMLB"}
FUTURE_SLUGS = ["nfl-champ-2027-02-14-w", "nba-champ-2027-06-18-w", "nhl-champ-2027-06-18-w", "mlb-ws-2027-10-30-w"]


def pm_event(out: Path, slug: str) -> dict | None:
    """One Polymarket US event by slug, cached (None when it does not exist)."""
    path = out / "pm_events" / f"{slug}.json"
    if path.exists():
        data = json.loads(path.read_text())
    else:
        try:
            data = get(PM, f"/v1/events/slug/{slug}").get("event")
        except urllib.error.HTTPError:
            data = None
        if data is None and slug.startswith("aec-"):
            # Many game events 404 by event slug, but the game's moneyline market (same slug) resolves.
            market = get(PM, f"/v1/market/slug/{slug}").get("market")
            if market:
                teams = [(s.get("team") or {}).get("name") for s in market.get("marketSides") or []]
                data = {"slug": slug, "title": " vs. ".join(filter(None, teams)), "startTime": market.get("gameStartTime"),
                        "markets": [market]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    return data


def kalshi_events_in_window(out: Path, series: str) -> dict[str, list[dict]]:
    events = by_event(kalshi_markets(out, series))
    return {e: ms for e, ms in events.items()
            if any(SINCE <= (ts(m.get("close_time")) or SINCE - timedelta(1)) <= UNTIL + timedelta(days=400) for m in ms)}


def candidate_slugs(out: Path) -> list[str]:
    """Polymarket US slugs built from Kalshi's events of the past year: the full
    Polymarket US catalog is too large to list (300,000+ closed events)."""
    slugs: list[str] = []

    def day(m: dict, shift: int = 0) -> str:
        return ((at(m["close_time"]) - timedelta(hours=5)).date() + timedelta(days=shift)).isoformat()
    for ms in kalshi_events_in_window(out, "KXFEDDECISION").values():
        slugs += [f"usfed-fomc-{day(ms[0], s)}" for s in (0, 1, -1)]
    for (prefix, kind), series in CPI_SERIES.items():
        for ev, ms in kalshi_events_in_window(out, series).items():
            mon = ev.rsplit("-", 1)[-1][2:].lower()
            slugs += [f"{prefix}-{mon}-{kind}-{day(ms[0], s)}" for s in (0, 1, -1)]
    for series, prefix in (("KXPAYROLLS", "usnfp-sa"), ("KXU3", "usunemp-sa")):
        for ev, ms in kalshi_events_in_window(out, series).items():
            month = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
                     "october", "november", "december"][MONTHS.index(ev.rsplit("-", 1)[-1][2:].lower())]
            slugs += [f"{prefix}-{month}-{day(ms[0], s)}" for s in (0, 1, -1)]
    slugs += FUTURE_SLUGS
    for league, series in GAMES.items():
        if league not in ("nfl", "nba"):
            continue
        for ev, ms in kalshi_events_in_window(out, series).items():
            m = re.match(rf"{series}-(\d\d)([A-Z]{{3}})(\d\d)([A-Z]+)$", ev)
            if not m or len(ms) != 2:
                continue
            codes = [x["ticker"].rsplit("-", 1)[-1] for x in ms]
            away = next((c for c in codes if m[4].startswith(c) and m[4][len(c):] in codes), None)
            if not away:
                continue
            home = m[4][len(away):]
            date = datetime(2000 + int(m[1]), MONTHS.index(m[2].lower()) + 1, int(m[3]), tzinfo=UTC).date()
            if not (SINCE.date() <= date <= UNTIL.date()):
                continue
            slugs += [f"aec-{league}-{away.lower()}-{home.lower()}-{(date + timedelta(days=s)).isoformat()}" for s in (0, 1, -1)]
    return list(dict.fromkeys(slugs))


def resolve_events(out: Path, workers: int = 8) -> list[dict]:
    slugs = candidate_slugs(out)
    print(f"looking up {len(slugs)} candidate Polymarket US slugs", flush=True)
    with cf.ThreadPoolExecutor(workers) as pool:
        found = [e for e in pool.map(lambda s: pm_event(out, s), slugs) if e]
    print(f"found {len(found)} events", flush=True)
    return found


def build_pairs(out: Path) -> list[dict]:
    events = resolve_events(out)
    pairs = (fed_pairs(events, out) + cpi_pairs(events, out) + jobs_pairs(events, out)
             + futures_pairs(events, out) + game_pairs(events, out, ["nfl", "nba"]))
    (out / "pairs.json").write_text(json.dumps(pairs, indent=1))
    return pairs


# -- minute data -----------------------------------------------------------------------

def pm_series(slug: str, start: datetime, end: datetime) -> list[tuple[int, float, float]]:
    rows: dict[int, tuple[float, float]] = {}
    t = start
    while t < end:
        stop = min(end, t + timedelta(hours=24))
        hist = get(PM, "/v1/price-history", {"symbol": slug, "timestamp.startTimestamp": int(t.timestamp()),
                                             "timestamp.endTimestamp": int(stop.timestamp()), "fidelity": 1}).get("history") or []
        for h in hist:
            rows[int(h["timestamp"])] = (float(h.get("longPrice") or 0), float(h.get("shortPrice") or 0))
        t = stop
    return [(k, *v) for k, v in sorted(rows.items())]


def dollars(d: dict, key: str) -> float | None:
    v = (d or {}).get(f"{key}_dollars", (d or {}).get(key))
    return None if v in (None, "") else float(v)


def kalshi_series_minutes(p: dict, start: datetime, end: datetime) -> list[tuple[int, float | None, float | None]]:
    rows = []
    t = start
    path = (f"/historical/markets/{p['k_ticker']}/candlesticks" if p["k_historical"]
            else f"/series/{p['k_series']}/markets/{p['k_ticker']}/candlesticks")
    while t < end:
        stop = min(end, t + timedelta(minutes=4000))
        for c in get(KALSHI, path, {"start_ts": int(t.timestamp()), "end_ts": int(stop.timestamp()),
                                    "period_interval": 1}).get("candlesticks") or []:
            rows.append((int(c["end_period_ts"]), dollars(c.get("yes_bid"), "close"), dollars(c.get("yes_ask"), "close")))
        t = stop
    return rows


def fetch_one(out: Path, p: dict) -> str:
    path = out / "minutes" / f"{p['pm_slug']}__{p['k_ticker']}.json"
    if path.exists():
        return "cached"
    start, end = at(p["start"]), at(p["end"])
    data = {"pm": pm_series(p["pm_slug"], start, end), "k": kalshi_series_minutes(p, start - timedelta(hours=6), end)}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return "fetched"


def fetch(out: Path, workers: int) -> None:
    pairs = json.loads((out / "pairs.json").read_text())
    done = 0
    with cf.ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(fetch_one, out, p): p for p in pairs}
        for f in cf.as_completed(futures):
            done += 1
            try:
                f.result()
            except Exception as exc:  # noqa: BLE001 -- keep going; a rerun retries
                print(f"failed {futures[f]['pm_slug']} {futures[f]['k_ticker']}: {exc}", flush=True)
            if done % 50 == 0:
                print(f"{done}/{len(pairs)}", flush=True)


# -- analysis --------------------------------------------------------------------------

def fee(rate: float, price: float) -> float:
    return rate * price * (1 - price)


def minute_grid(p: dict, data: dict) -> list[tuple[int, float, float, float, float]]:
    """(minute, pm_yes_ask, pm_no_ask, k_yes_bid, k_yes_ask) at each minute both venues are quoted."""
    # Carry Kalshi's last quoted bid/ask forward: candles exist only for minutes with activity.
    filled, bid, ask = [], None, None
    for t, b, a in sorted(data["k"]):
        bid = b if b is not None else bid
        ask = a if a is not None else ask
        filled.append((t, bid, ask))
    k_times = [r[0] for r in filled]
    grid = []
    listed = data["pm"][0][0] if data["pm"] else 0
    healthy = 0
    for t, long_price, short_price in data["pm"]:
        # Placeholder or emptied books: a locked, crossed or very wide quote is not tradeable, and
        # Polymarket US's display prices jump around for a few minutes after its book empties.
        pm_spread = long_price + short_price - 1
        healthy = healthy + 1 if MIN_SPREAD <= pm_spread <= MAX_SPREAD else 0
        # A candle's end_period_ts closes the minute it describes: use the last one ended by t.
        i = bisect.bisect_right(k_times, t) - 1
        if i < 0 or t < listed + LISTING_SKIP or healthy < HEALTHY_MINUTES:
            continue
        bid, ask = filled[i][1], filled[i][2]
        if bid is None or ask is None or not (MIN_SPREAD <= ask - bid <= MAX_SPREAD):
            continue
        grid.append((t, long_price, short_price, bid, ask))
    return grid


def edges(p: dict, row: tuple) -> list[tuple[str, float, float]]:
    """(direction, cost incl. fees, net edge per set) for both ways of buying a full set."""
    _, pm_yes, pm_no, k_bid, k_ask = row
    out = []
    if k_ask is not None and 0 < k_ask < 1 and 0 < pm_no < 1:
        cost = k_ask + pm_no + fee(p["k_fee"], k_ask) + fee(p["pm_fee"], pm_no)
        out.append(("kalshi_yes+pm_no", cost, 1 - cost))
    if k_bid is not None and 0 < k_bid < 1 and 0 < pm_yes < 1:
        k_no = 1 - k_bid
        cost = pm_yes + k_no + fee(p["k_fee"], k_no) + fee(p["pm_fee"], pm_yes)
        out.append(("pm_yes+kalshi_no", cost, 1 - cost))
    return out


def episodes(p: dict, grid: list[tuple], threshold: float) -> list[dict]:
    found, open_ = [], {}
    settle = at(p["settle"]).timestamp()
    for _i, row in enumerate(grid):
        t = row[0]
        live = {d: (c, e) for d, c, e in edges(p, row) if e > threshold}
        for d in list(open_):
            if d not in live or t - open_[d]["last"] > 180:
                found.append(open_.pop(d))
        for d, (cost, edge) in live.items():
            ep = open_.get(d)
            if ep is None:
                open_[d] = ep = {"kind": p["kind"], "label": p["label"], "direction": d, "pm_slug": p["pm_slug"],
                                 "k_ticker": p["k_ticker"], "start": t, "last": t, "minutes": 0,
                                 "entry_edge": edge, "entry_cost": cost, "max_edge": edge,
                                 "days_to_settle": max((settle - t) / 86400, 1 / 24)}
            ep["last"] = t
            ep["minutes"] += 1
            ep["max_edge"] = max(ep["max_edge"], edge)
    found.extend(open_.values())
    for ep in found:
        ep["return"] = ep["entry_edge"] / ep["entry_cost"]
        ep["apr"] = ep["return"] * 365 / ep["days_to_settle"]
        ep["start_iso"] = datetime.fromtimestamp(ep["start"], UTC).isoformat()
    return found


def analyze(out: Path, thresholds: list[float]) -> None:
    pairs = json.loads((out / "pairs.json").read_text())
    all_eps: list[dict] = []
    coverage: dict[str, dict] = {}
    for p in pairs:
        path = out / "minutes" / f"{p['pm_slug']}__{p['k_ticker']}.json"
        if not path.exists():
            continue
        grid = minute_grid(p, json.loads(path.read_text()))
        c = coverage.setdefault(p["kind"], {"pairs": 0, "pairs_with_data": 0, "minutes": 0})
        c["pairs"] += 1
        if grid:
            c["pairs_with_data"] += 1
            c["minutes"] += len(grid)
        for threshold in thresholds:
            for ep in episodes(p, grid, threshold):
                ep["threshold"] = threshold
                all_eps.append(ep)
    with open(out / "episodes.csv", "w", newline="") as f:
        fields = ["threshold", "kind", "label", "direction", "start_iso", "minutes", "entry_edge", "max_edge",
                  "entry_cost", "return", "days_to_settle", "apr", "pm_slug", "k_ticker"]
        w = csv.DictWriter(f, fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(all_eps, key=lambda e: (e["threshold"], e["kind"], e["start"])))
    summary = {"coverage": coverage, "by_threshold": {}}
    for threshold in thresholds:
        rows = [e for e in all_eps if e["threshold"] == threshold]
        kinds = {}
        for kind in sorted({e["kind"] for e in rows} | set(coverage)):
            r = [e for e in rows if e["kind"] == kind]
            mins = sorted(e["minutes"] for e in r)
            kinds[kind] = {"episodes": len(r), "pairs_with_episode": len({(e["pm_slug"], e["k_ticker"]) for e in r}),
                           "median_minutes": mins[len(mins) // 2] if mins else None,
                           "p90_minutes": mins[int(len(mins) * 0.9)] if mins else None,
                           "lasting_5min_plus": sum(m >= 5 for m in mins),
                           "lasting_60min_plus": sum(m >= 60 for m in mins),
                           "mean_entry_edge": sum(e["entry_edge"] for e in r) / len(r) if r else None,
                           "median_entry_edge": sorted(e["entry_edge"] for e in r)[len(r) // 2] if r else None,
                           "median_apr": sorted(e["apr"] for e in r)[len(r) // 2] if r else None,
                           "median_days_to_settle": sorted(e["days_to_settle"] for e in r)[len(r) // 2] if r else None,
                           "sum_entry_edge_per_contract": sum(e["entry_edge"] for e in r)}
        summary["by_threshold"][str(threshold)] = kinds
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["pairs", "fetch", "analyze"])
    ap.add_argument("--out", type=Path, default=Path.home() / "czquant-runs" / "history-study")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--thresholds", default="0,0.01,0.02")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.step == "pairs":
        pairs = build_pairs(args.out)
        counts: dict[str, int] = {}
        for p in pairs:
            counts[p["kind"]] = counts.get(p["kind"], 0) + 1
        print(json.dumps(counts, indent=1))
    elif args.step == "fetch":
        fetch(args.out, args.workers)
    else:
        analyze(args.out, [float(x) for x in args.thresholds.split(",")])


if __name__ == "__main__":
    main()


# -- report tables ---------------------------------------------------------------------

def clean_stats(out: Path, threshold: float = 0.01, max_edge: float = 0.10, launch_hours: float = 24,
                max_kalshi_age_min: float = 60, size: int = 100) -> dict:
    """Per market type: the episodes a trader could plausibly have taken, with outliers apart.

    Kept: entry edge <= max_edge, not within launch_hours of Polymarket US's first quote, and
    Kalshi's last quote under max_kalshi_age_min old at entry. Profit assumes `size` contracts
    per episode held to settlement (depth history does not exist, so size is an assumption)."""
    pairs = {(p["pm_slug"], p["k_ticker"]): p for p in json.loads((out / "pairs.json").read_text())}
    meta: dict[tuple, tuple[int, list[int]]] = {}
    for key in pairs:
        path = out / "minutes" / f"{key[0]}__{key[1]}.json"
        if path.exists():
            d = json.loads(path.read_text())
            meta[key] = (d["pm"][0][0] if d["pm"] else 0, sorted(r[0] for r in d["k"]))
    with open(out / "episodes.csv") as f:
        rows = [e for e in csv.DictReader(f) if float(e["threshold"]) == threshold]
    result: dict[str, dict] = {}
    for kind in sorted({p["kind"] for p in pairs.values()}):
        kept, outliers = [], {"edge_over_max": 0, "launch": 0, "stale_kalshi": 0}
        for e in (r for r in rows if r["kind"] == kind):
            key = (e["pm_slug"], e["k_ticker"])
            start = int(datetime.fromisoformat(e["start_iso"]).timestamp())
            listed, k_times = meta.get(key, (0, []))
            i = bisect.bisect_right(k_times, start) - 1
            age = (start - k_times[i]) / 60 if i >= 0 else math.inf
            if float(e["entry_edge"]) > max_edge:
                outliers["edge_over_max"] += 1
            elif start < listed + launch_hours * 3600:
                outliers["launch"] += 1
            elif age > max_kalshi_age_min:
                outliers["stale_kalshi"] += 1
            else:
                kept.append(e)
        mins = sorted(int(e["minutes"]) for e in kept)
        edge = sorted(float(e["entry_edge"]) for e in kept)
        ret = sorted(float(e["return"]) for e in kept)
        apr = sorted(float(e["apr"]) for e in kept)
        days = sorted(float(e["days_to_settle"]) for e in kept)
        lasting = [e for e in kept if int(e["minutes"]) >= 5]
        def med(xs):
            return xs[len(xs) // 2] if xs else None
        kind_pairs = [p for p in pairs.values() if p["kind"] == kind]
        result[kind] = {
            "pairs": len(kind_pairs), "pairs_with_data": sum(k in meta for k in pairs if pairs[k]["kind"] == kind),
            "events": len({p["label"].split(":")[0] for p in kind_pairs}),
            "episodes": len(kept), "pairs_with_episode": len({(e["pm_slug"], e["k_ticker"]) for e in kept}),
            "median_minutes": med(mins), "p90_minutes": mins[int(len(mins) * 0.9)] if mins else None,
            "share_5min_plus": len(lasting) / len(kept) if kept else None,
            "share_60min_plus": sum(m >= 60 for m in mins) / len(kept) if kept else None,
            "median_edge": med(edge), "median_return": med(ret), "median_days_to_settle": med(days),
            "median_apr": med(apr),
            "profit_all_at_size": sum(float(e["entry_edge"]) for e in kept) * size,
            "profit_5min_plus_at_size": sum(float(e["entry_edge"]) for e in lasting) * size,
            "capital_5min_plus_at_size": sum(float(e["entry_cost"]) for e in lasting) * size,
            "outliers": outliers}
    (out / f"clean_stats_{threshold}.json").write_text(json.dumps(result, indent=1))
    return result
