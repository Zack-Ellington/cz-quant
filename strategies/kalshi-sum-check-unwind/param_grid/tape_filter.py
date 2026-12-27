"""Reduce raw order-book tape to the rows that can change a sum-unwind decision.

An event is recorded in full while some basket on its real depth passes the loosest settings
of the grid (`feasible`: MIN_NET, the 5% hurdle and the 2000% APR ceiling, any size up to 500
sets), and for TAIL seconds after, long enough for the arrival, the repairs and the next look.
Less cash, tighter thresholds and our own earlier fills can only remove sizes, so no
combination could have traded on a dropped row. Between windows its changed books are kept
once a minute, for discovery quotes and refill timing.

`scan` reduces one independently readable file (an hour of the old tape opens with a
checkpoint of every book; a market monitor session opens with snapshots) and `merge` joins them. The strategy blocks entries when the
newest message of the whole feed is old, which a reduced tape cannot show, so `scan` also
records exactly when that was the case.

    python -m param_grid tape_filter scan  --meta meta.json.gz --raw RAW --out scans
    python -m param_grid tape_filter scan  --meta meta.json.gz --captures CAPTURES --out scans
    python -m param_grid tape_filter merge --meta meta.json.gz --scans scans --out tape.pkl
"""

from __future__ import annotations

import argparse
import gzip
import math
import pickle
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import orjson
from paper_ws import settle_estimate

from param_grid import catalog
from param_grid.priority import lower

TAIL = 30.0        # seconds a scan keeps after a gap closes
REPLAY_TAIL = 5.0  # and a replay: the arrival and three repairs a second apart
CADENCE = 60.0     # seconds between kept books outside windows
MAX_LAG = 0.5      # the trader's max_feed_lag, fixed in the grid
SETTLE_IN = 60.0   # after a reconnect, books are rebuilt one by one: block entries this long
EPS = 1e-9
MIN_DAYS = 1 / 24
MIN_NET, RISK_FREE, MAX_APR, MAX_SETS = 0.05, 0.05, 20.0, 500  # loosest grid values; the last three are fixed
MID_FLOOR = 0.85   # the trader refuses a mid sum below 0.90; the margin allows for our own fills
Row = dict[str, Any]
Frame = tuple[float, int | None, str, str, Any]  # at, exchange ms, ticker, kind, payload


# ------------------------------------------------------------------ reading both formats

def _qty(value: Any) -> int:
    return round(float(value) * 100)


def _price(value: Any) -> str:
    return f"{float(value):.4f}"


def _sides(msg: Row) -> dict[str, dict[str, int]]:
    out = {}
    for side in ("yes", "no"):
        rows = msg.get(side + "_dollars_fp", msg.get(side + "_dollars"))
        scale = 1
        if rows is None:
            rows, scale = msg.get(side) or [], 100
        out[side] = {_price(float(p) / scale): _qty(q) for p, q in rows if float(q) > 0}
    return out


def _delta(msg: Row) -> tuple[str, str, int]:
    price = msg["price_dollars"] if "price_dollars" in msg else float(msg["price"]) / 100
    return msg["side"], _price(price), _qty(msg["delta_fp"] if "delta_fp" in msg else msg["delta"])


def read_tape(path: Path, wanted: set[bytes]) -> Iterator[Frame]:
    """PR 57 format. Untraded markets are recognised from the line's prefix and not parsed."""
    with gzip.open(path, "rb") as stream:
        for line in stream:
            # {"v":1,"ts_local":1798149600001881,"ts_exchange":1798149599993,"ticker":"X","type":"delta",...
            head = line[:200]
            a = head.find(b'"ts_local":') + 11
            b = head.find(b",", a)
            at = int(head[a:b]) / 1e6
            c = b + 15  # past ,"ts_exchange":
            d = head.find(b",", c)
            raw = head[c:d]
            sent = None if raw == b"null" else int(raw)
            if head[d + 10:d + 11] == b'"':  # ,"ticker":"X"
                e = head.find(b'"', d + 11)
                ticker = head[d + 11:e]
                kind = head[e + 10:head.find(b'"', e + 10)]
                if ticker not in wanted:
                    if kind == b"delta":
                        yield at, sent, "", "beat", None
                    continue
                msg = orjson.loads(line)["payload"]
                name = ticker.decode()
                if kind == b"delta":
                    yield at, sent, name, "delta", _delta(msg["msg"])
                elif kind == b"snapshot":
                    yield at, sent, name, "book", _sides(msg["msg"])
                elif kind == b"checkpoint":
                    yield at, sent, name, "checkpoint", {
                        s: {_price(p): _qty(q) for p, q in msg[s] if q > 0} for s in ("yes", "no")}
                elif kind == b"gap":
                    yield at, None, name, "gap", None
            else:
                row = orjson.loads(line)
                if row["type"] in ("connect", "disconnect"):
                    yield at, None, "", row["type"], None
                elif row["type"] == "meta" and row["payload"].get("event") == "file":
                    yield at, None, "", "file", row["payload"].get("books")


def read_capture(paths: Iterable[Path], wanted: set[bytes]) -> Iterator[Frame]:
    """`czquant monitor market --record` format: one session, segments in order.

    Untraded markets' updates are recognised from the line and not parsed, as in `read_tape`."""
    for path in paths:
        with gzip.open(path, "rb") as stream:
            for line in stream:
                if b'"kind":"frame"' not in line[:60]:
                    if len(line) < 200 and (row := orjson.loads(line))["kind"] == "ready":
                        yield row["at"], None, "", "ready", None
                    continue
                if b'"type":"orderbook_delta"' in line[:120]:
                    a = line.find(b'"market_ticker":"') + 17
                    if line[a:line.find(b'"', a)] not in wanted:
                        b = line.find(b'"sending_ts_ms":') + 16
                        sent = int(line[b:line.find(b",", b)]) if b > 15 else orjson.loads(line)["frame"]["msg"].get("ts_ms")
                        yield float(line[6:line.find(b",")]), sent, "", "beat", None
                        continue
                row = orjson.loads(line)
                frame = row["frame"]
                msg = frame.get("msg", {})
                sent = frame.get("sending_ts_ms") or msg.get("ts_ms")
                name = msg.get("market_ticker", "")
                if frame["type"] == "orderbook_delta":
                    yield row["at"], sent, name, "delta", _delta(msg)
                elif frame["type"] == "orderbook_snapshot" and name.encode() in wanted:
                    yield row["at"], sent, name, "book", _sides(msg)


# ------------------------------------------------------------------ one file

@dataclass
class Event:
    name: str
    markets: list[Row]
    fee: float
    legs: list[str] = field(default_factory=list)
    until: float = -math.inf   # rows are kept up to here; inf while a gap is open
    turn: float = -math.inf    # membership is valid before this time
    near: bool = False         # best prices alone allow a gain
    settles: float | None = None
    entered: bool = False
    dirty: set[str] = field(default_factory=set)

    def refresh(self, at: float) -> None:
        active = [m for m in self.markets if catalog.status_at(m, at) == "active"]
        self.legs = [m["ticker"] for m in active]
        self.settles = settle_estimate(active, at)[0] if active else None
        self.turn = min((t for m in self.markets for t in catalog.changes(m) if t > at), default=math.inf)


@dataclass
class Scan:
    """What one file contributes. Rows are (at, order, ticker, kind, payload)."""
    start: float = 0.0
    end: float = 0.0
    fresh: bool = False                                         # opened without a checkpoint
    windows: dict[str, list] = field(default_factory=dict)      # event -> rows inside gap windows
    head: dict[str, list] = field(default_factory=dict)         # event -> changes in the first TAIL seconds
    quiet: dict[str, list] = field(default_factory=dict)        # event -> once-a-minute books
    entry: dict[str, float] = field(default_factory=dict)       # event -> all legs first booked
    until: dict[str, float] = field(default_factory=dict)       # event -> keep rows until, past the end
    stale: list[tuple[float, float]] = field(default_factory=list)
    rows: int = 0
    seconds: float = 0.0


class Books:
    """Integer books with best prices, and the cost test."""

    def __init__(self) -> None:
        self.books: dict[str, dict[str, dict[str, int]]] = {}
        self.top: dict[str, list[float]] = {}  # ticker -> [best yes bid, best no bid]

    def set(self, ticker: str, sides: dict[str, dict[str, int]]) -> bool:
        self.books[ticker] = sides
        top = [max(map(float, sides[s]), default=0.0) for s in ("yes", "no")]
        moved, self.top[ticker] = self.top.get(ticker) != top, top
        return moved

    def apply(self, ticker: str, side: str, price: str, change: int) -> bool:
        levels = self.books[ticker][side]
        left = levels.get(price, 0) + change
        if left > 0:
            levels[price] = left
        else:
            levels.pop(price, None)
        i, value = (0 if side == "yes" else 1), float(price)
        top = self.top[ticker]
        if value < top[i]:
            return False
        best = value if left > 0 else max(map(float, levels), default=0.0)
        if best == top[i]:
            return False
        top[i] = best
        return True

    def copy(self, ticker: str) -> dict[str, dict[str, int]]:
        return {s: dict(v) for s, v in self.books[ticker].items()}

    def near(self, legs: list[str], fee: float) -> bool:
        """Could one YES set or one NO set pay more than it costs, before rounding fees up?"""
        if len(legs) < 2:
            return False
        long, short, f = 0.0, 0.0, 0.07 * fee
        for t in legs:
            top = self.top.get(t)
            if top is None:
                return False
            yes, no = top
            ask = 1 - no
            long += ask + f * ask * no if no else 9.0
            short += 1 - yes + f * yes * (1 - yes) if yes else 9.0
        return long < 1 - EPS or short < len(legs) - 1 - EPS


def feasible(legs: list[dict[str, dict[str, int]]], fee: float, days: float, cash: float = math.inf) -> bool:
    """Does any size of a YES or NO set pass the loosest grid settings on these books for at most `cash` dollars?"""
    n = len(legs)
    mid = sum((max(map(float, b["yes"]), default=0.0) + 1 - max(map(float, b["no"]), default=0.0)) / 2 for b in legs)
    if mid < MID_FLOOR:
        return False
    days = max(days, MIN_DAYS)
    hurdle = (1 + RISK_FREE) ** (days / 365) - 1
    rate = 0.07 * fee
    for side, payout in (("no", 1), ("yes", n - 1)):  # a YES set buys against NO bids and the reverse
        ladders = [sorted(((float(p), q / 100) for p, q in b[side].items()), reverse=True) for b in legs]
        if not all(ladders):
            continue
        at = [0] * n
        left = [ladder[0][1] for ladder in ladders]
        paid, base = [0.0] * n, [0.0] * n
        for size in range(1, MAX_SETS + 1):
            smooth = 0.0  # cost before fees are rounded up: a floor for every larger size
            for i, ladder in enumerate(ladders):
                need = 1.0
                while need > EPS:
                    if left[i] <= EPS:
                        at[i] += 1
                        if at[i] == len(ladder):
                            break
                        left[i] = ladder[at[i]][1]
                    take = min(need, left[i])
                    price = 1 - ladder[at[i]][0]
                    paid[i] += take * price
                    base[i] += take * price * (1 - price)
                    left[i] -= take
                    need -= take
                if need > EPS:
                    break
                smooth += paid[i] + rate * base[i]
            else:
                cost = sum(paid) + sum(math.ceil(round(rate * b * 100, 6)) / 100 for b in base)
                if cost > cash + 1e-6:
                    break
                net = payout * size - cost
                if (net >= MIN_NET - 1e-6 and net - cost * hurdle > -1e-6
                        and math.log1p(net / cost) * 365 / days <= math.log1p(MAX_APR) + 1e-6):
                    return True
                marginal = sum((1 - lad[j][0]) for lad, j in zip(ladders, at, strict=True))
                if marginal >= payout and payout * size - smooth < MIN_NET:
                    break
                continue
            break
    return False


def index(meta: Row) -> tuple[dict[str, str], dict[str, Event]]:
    events = {k: Event(k, e["markets"], float((meta["series"].get(e["series_ticker"]) or {}).get("fee_multiplier", 1)))
              for k, e in meta["events"].items()}
    return {m["ticker"]: k for k, e in events.items() for m in e.markets}, events


def scan(frames: Iterable[Frame], meta: Row, *, everything: bool = False, slack: float = 0.0,
         cash: float = math.inf, tail: float = TAIL) -> Scan:
    """Reduce one readable stretch. `everything` keeps every row of every event, to check the reduction.

    slack is the clock's offset less its uncertainty (seconds): lag = now - (sent + slack)."""
    began = time.perf_counter()
    owner, events = index(meta)
    out, books = Scan(), Books()
    last = tick = sent_at = -math.inf
    order = 0
    ready: float | None = None  # a capture says when its opening books are complete
    first = True
    checkpointed = False
    pending: dict[str, Event] = {}  # events changed at `last`: rows with one receipt time act together

    def keep(store: dict[str, list], name: str, at: float, ticker: str, kind: str, payload: Any) -> None:
        nonlocal order
        order += 1
        store.setdefault(name, []).append((at, order, ticker, kind, payload))

    def look(e: Event, at: float) -> None:
        if everything or (e.near and e.settles is not None and e.settles > at and feasible(
                [books.books[t] for t in e.legs], e.fee, (e.settles - at) / 86400, cash)):
            if at > e.until:
                for t in e.legs:
                    if t in books.books:
                        keep(out.windows, e.name, at, t, "book", books.copy(t))
                e.dirty.clear()
            e.until = math.inf
        elif e.until == math.inf:
            e.until = at + tail

    for at, sent, ticker, kind, payload in frames:
        if first:
            out.start, first = at, False
            out.fresh = kind != "file" or not payload
            tick = math.floor(at / CADENCE) * CADENCE + CADENCE
            checkpointed = not out.fresh
        elif checkpointed and kind != "checkpoint":
            checkpointed = False
            for e in events.values():
                e.refresh(out.start)
                if e.legs and all(t in books.books for t in e.legs):
                    e.entered = True
                    out.entry[e.name] = out.start
                    for t in e.legs:
                        keep(out.quiet, e.name, out.start, t, "book", books.copy(t))
                    e.near = books.near(e.legs, e.fee)
                    look(e, out.start)
        out.rows += 1
        if kind == "file":
            continue
        if at > last and pending:
            for e in pending.values():
                look(e, last)
            pending.clear()
        if kind != "checkpoint":
            stale_from = max(last, sent_at + MAX_LAG)
            if last > 0 and sent_at > 0 and at > stale_from:
                if out.stale and out.stale[-1][1] >= stale_from:
                    out.stale[-1] = (out.stale[-1][0], max(at, out.stale[-1][1]))
                else:
                    out.stale.append((stale_from, at))
            if sent is not None:
                sent_at = sent / 1000 + slack
            while at > tick:  # a book kept at a tick must be kept at the same tick again by `shrink`
                for e in events.values():
                    if e.dirty:
                        for t in e.dirty:
                            if t in books.books:
                                keep(out.quiet, e.name, tick, t, "book", books.copy(t))
                        e.dirty.clear()
                    if tick >= e.turn:  # a leg opened, closed or settled
                        e.refresh(tick)
                        e.near = books.near(e.legs, e.fee)
                        look(e, tick)
                tick += CADENCE
        last = at
        if kind == "beat":
            continue
        if kind == "ready":
            ready = at if ready is None else ready
            continue
        if kind == "disconnect":
            out.stale.append((at, at + SETTLE_IN))
            continue
        if kind == "connect":
            out.stale.append((at, at + SETTLE_IN))
            continue
        name = owner[ticker]
        e = events[name]
        if kind == "gap":
            out.stale.append((at, at + SETTLE_IN))
            continue
        if kind == "checkpoint":
            books.set(ticker, payload)
            continue
        turned = at >= e.turn or not e.legs
        if turned:  # the legs may have changed, so what was near before says nothing
            e.refresh(at)
        if kind == "delta":
            if ticker not in books.books:
                continue
            moved = books.apply(ticker, *payload)
        else:
            moved = books.set(ticker, {s: dict(v) for s, v in payload.items()})
        if at <= e.until:
            keep(out.windows, name, at, ticker, kind, payload)
        else:
            e.dirty.add(ticker)
            if at <= out.start + TAIL:
                keep(out.head, name, at, ticker, kind, payload)
        if not e.entered and e.legs and all(t in books.books for t in e.legs):
            e.entered = True
            out.entry[name] = at
            for t in e.legs:
                keep(out.quiet, name, at, t, "book", books.copy(t))
        if moved or turned:
            e.near = books.near(e.legs, e.fee)
        if e.near or everything or e.until == math.inf:
            pending[name] = e
    for e in pending.values():
        look(e, last)
    for e in events.values():
        for t in e.dirty:
            if t in books.books:
                keep(out.quiet, e.name, last, t, "book", books.copy(t))
    out.end = last
    out.until = {e.name: e.until for e in events.values() if e.until > last}
    if out.fresh:
        out.stale.append((out.start, out.start + SETTLE_IN if ready is None else ready))
    out.seconds = time.perf_counter() - began
    return out


# ------------------------------------------------------------------ joining

@dataclass
class Tape:
    """The reduced recording: rows sorted by time, and when the feed was too old to trade on."""
    start: float
    end: float
    rows: list[tuple[float, str, str, Any]]       # at, ticker, kind, payload
    entry: dict[str, float]                        # event -> first time every leg had a book
    stale: list[tuple[float, float]]
    events: dict[str, Row]                         # raw metadata of the kept events
    series: dict[str, Row]
    note: Row = field(default_factory=dict)


def _union(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        elif b > a:
            out.append((a, b))
    return out


def merge(scans: list[Scan], meta: Row, everything: bool = False) -> Tape:
    scans = sorted(scans, key=lambda s: s.start)
    kept = {n for s in scans for n in s.windows}
    rows: list[tuple[float, int, int, str, str, Any]] = []
    entry: dict[str, float] = {}
    stale: list[tuple[float, float]] = []
    carry: dict[str, float] = {}
    for i, s in enumerate(scans):
        if i:
            gap = s.start - scans[i - 1].end
            if gap > MAX_LAG:
                stale.append((scans[i - 1].end + MAX_LAG, s.start))
        stale += s.stale
        for n, at in s.entry.items():
            if n in kept:
                entry.setdefault(n, at)
        for store in (s.quiet, s.windows):
            for n, items in store.items():
                if n in kept:
                    rows += [(at, i, k, t, kind, p) for at, k, t, kind, p in items]
        for n, items in s.head.items():
            limit = min(carry.get(n, -math.inf), s.start + TAIL)
            rows += [(at, i, k, t, kind, p) for at, k, t, kind, p in items if at <= limit]
        carry = s.until
    start, end = scans[0].start, scans[-1].end
    rows.sort(key=lambda r: r[:3])
    return Tape(start, end, [(at, t, kind, p) for at, _, _, t, kind, p in rows], entry, _union(stale),
                {n: meta["events"][n] for n in kept},
                {k: v for k, v in meta["series"].items() if k in {meta["events"][n]["series_ticker"] for n in kept}},
                {"files": len(scans), "raw_rows": sum(s.rows for s in scans), "everything": everything})


def shrink(tape: Tape, cash: float, tail: float = REPLAY_TAIL) -> Tape:
    """The same recording for baskets of at most `cash` dollars: fewer prices matter to a small pool."""
    meta = {"events": tape.events, "series": tape.series}
    small = merge([scan(((at, None, t, kind, p) for at, t, kind, p in tape.rows), meta, cash=cash, tail=tail)], meta)
    return Tape(tape.start, tape.end, small.rows, {n: tape.entry[n] for n in small.events if n in tape.entry},
                tape.stale, small.events, small.series, {**tape.note, "cash": cash})


# ------------------------------------------------------------------ command line

def _key(path: Path) -> str:
    return f"{path.parent.name}-{path.name.removesuffix('.jsonl.gz')}"


def _job(args: tuple[Path, Path, Path]) -> str:
    """`path` is one hour of the old tape, or the directory of one monitor session."""
    path, meta_path, out = args
    lower()
    target = out / f"{path.name if path.is_dir() else _key(path)}.pkl"
    if target.exists():
        return f"{target.name} exists"
    meta = catalog.load(meta_path)
    wanted = {m["ticker"].encode() for e in meta["events"].values() for m in e["markets"]}
    result = scan(read_capture(sorted(path.glob("*.jsonl.gz")), wanted) if path.is_dir() else read_tape(path, wanted), meta)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(pickle.dumps(result, protocol=5))
    tmp.replace(target)
    kept = sum(map(len, result.windows.values()))
    return (f"{target.name}: {result.rows:,} rows in {result.seconds:.0f}s, {len(result.windows)} events with "
            f"possible gaps, {kept:,} window rows, {sum(map(len, result.quiet.values())):,} quiet rows, "
            f"stale {sum(b - a for a, b in result.stale):.1f}s")


def unpickle(path: Path) -> Any:
    return pickle.loads(path.read_bytes())  # noqa: S301 -- working files this study wrote


def read_tape_file(path: Path) -> Tape:
    return unpickle(path)


def _load(path: Path, names: set[str] | None = None) -> Scan:
    """One hour's scan; with names, only those events' rows (the rest is most of the memory)."""
    result: Scan = unpickle(path)
    if names is not None:
        for store in (result.windows, result.head, result.quiet):
            for n in store.keys() - names:
                del store[n]
    return result


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("scan", "merge"))
    p.add_argument("--meta", type=Path, required=True)
    p.add_argument("--raw", type=Path, help="directory of <day>/<hour>.jsonl.gz files")
    p.add_argument("--captures", type=Path, help="directory of market monitor sessions, one directory each")
    p.add_argument("--scans", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    a = p.parse_args()
    if a.command == "scan":
        a.out.mkdir(parents=True, exist_ok=True)
        files = sorted(a.raw.glob("*/*.jsonl.gz"), key=_key) if a.raw else []
        if a.captures:  # the longest sessions first, so none is left running alone at the end
            files += sorted((d for d in a.captures.iterdir() if d.is_dir()), key=lambda d: -len(list(d.iterdir())))
        with Pool(a.workers, maxtasksperchild=4) as pool:
            for line in pool.imap_unordered(_job, [(f, a.meta, a.out) for f in files]):
                print(datetime.now(UTC).strftime("%H:%M:%S"), line, flush=True)
        return
    meta = catalog.load(a.meta)
    files = sorted(a.scans.glob("*.pkl"))
    kept = {n for f in files for n in _load(f).windows}
    tape = merge([_load(f, kept) for f in files], meta)
    a.out.write_bytes(pickle.dumps(tape, protocol=5))
    span = timedelta(seconds=round(tape.end - tape.start))
    print(f"{len(tape.rows):,} rows of {tape.note['raw_rows']:,}, {len(tape.events)} events, {span}, "
          f"entries blocked {sum(b - a_ for a_, b in tape.stale):.0f}s -> {a.out}")
