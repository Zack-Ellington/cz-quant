"""The research idea bank: validate idea files and generate the index.

One YAML file per idea in research/ideas/<id>.yaml; the format and the meaning of
each field are in docs/research-loop.md. Numbers live in the ledger and tables:
idea files only link to them.

    uv run python bank.py validate          # exit 1 on any problem
    uv run python bank.py index             # rewrite research/ideas/INDEX.md
    uv run python bank.py index --check     # exit 1 if INDEX.md is out of date
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path
from typing import Any

import yaml

IDEAS = Path(__file__).resolve().parents[1] / "ideas"

AUTHORS = ("user", "agent", "agent-on-request", "external")
RELATIONS = ("variant", "fix", "split", "merge", "inspired-by")
ORIGINS = ("theory", "research", "loop-feedback", "observation")
STAGES = ("idea", "backtest", "build", "paper", "live", "scaled", "retired", "rejected")
OWNERS = ("agent", "user")
ENDED = ("retired", "rejected")
REQUIRED = ("id", "title", "claim", "mechanism", "falsified_if", "author", "lineage",
            "origin", "operational", "goals", "status")
GOAL_KEYS = ("paper", "live", "scale_when", "kill_when")
ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
LOG_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} \S")


def load(directory: Path = IDEAS) -> dict[str, dict[str, Any]]:
    """Every idea file in the directory, keyed by file stem."""
    ideas = {}
    for path in sorted(directory.glob("*.yaml")):
        with path.open(encoding="utf-8") as f:
            ideas[path.stem] = yaml.safe_load(f) or {}
    return ideas


def _date(value: Any) -> bool:
    if isinstance(value, dt.date):
        return True
    try:
        dt.date.fromisoformat(str(value))
        return True
    except ValueError:
        return False


def problems(ideas: dict[str, dict[str, Any]]) -> list[str]:
    """Everything wrong with the bank, one line per problem; empty when valid."""
    out: list[str] = []
    for stem, idea in ideas.items():
        def bad(msg: str) -> None:
            out.append(f"{stem}: {msg}")

        for key in REQUIRED:
            if key not in idea:
                bad(f"missing {key}")
        if idea.get("id") != stem:
            bad(f"id {idea.get('id')!r} must match the file name")
        if not ID.match(stem):
            bad("id must be lowercase words joined by hyphens")
        for key in ("title", "claim", "mechanism"):
            if key in idea and not str(idea[key] or "").strip():
                bad(f"{key} is empty")
        if "falsified_if" in idea and not (isinstance(idea["falsified_if"], list) and idea["falsified_if"]):
            bad("falsified_if must list at least one result that kills the idea")

        if "author" in idea and idea["author"] not in AUTHORS:
            bad(f"author must be one of {', '.join(AUTHORS)}")

        origin = idea.get("origin") or {}
        kinds = origin.get("kinds") or []
        sources = origin.get("sources") or []
        if "origin" in idea:
            if not kinds or any(k not in ORIGINS for k in kinds):
                bad(f"origin.kinds must list one or more of {', '.join(ORIGINS)}")
            needs_source = [k for k in kinds if k == "loop-feedback"] + (["external"] if idea.get("author") == "external" else [])
            if needs_source and not sources:
                bad(f"origin.sources is required for {' and '.join(needs_source)}")
            if idea.get("author") == "agent-on-request" and not sources:
                bad("agent-on-request ideas quote the user's request in origin.sources")

        lineage = idea.get("lineage")
        if "lineage" in idea and not isinstance(lineage, list):
            bad("lineage must be a list (empty if the idea is new)")
        for entry in lineage if isinstance(lineage, list) else []:
            parent, relation = (entry or {}).get("idea"), (entry or {}).get("relation")
            if relation not in RELATIONS:
                bad(f"lineage relation {relation!r} must be one of {', '.join(RELATIONS)}")
            if parent == stem:
                bad("an idea cannot be its own parent")
            elif parent not in ideas:
                bad(f"lineage points at unknown idea {parent!r}")
            elif (ideas[parent].get("status") or {}).get("stage") == "rejected" and not entry.get("changed"):
                bad(f"lineage from rejected idea {parent!r} must say what changed (lineage[].changed)")

        goals = idea.get("goals")
        if "goals" in idea:
            if not isinstance(goals, dict) or any(not goals.get(k) for k in GOAL_KEYS):
                bad(f"goals must set {', '.join(GOAL_KEYS)} before any test")

        status = idea.get("status") or {}
        stage = status.get("stage")
        if "status" in idea:
            if stage not in STAGES:
                bad(f"status.stage must be one of {', '.join(STAGES)}")
            if not _date(status.get("since")):
                bad("status.since must be a date (YYYY-MM-DD)")
            if status.get("owner") not in OWNERS:
                bad(f"status.owner must be one of {', '.join(OWNERS)}")
            log = status.get("decision_log") or []
            if any(not LOG_LINE.match(str(line)) for line in log):
                bad("each decision_log line is text starting with its date: 'YYYY-MM-DD what was decided' "
                    "(quote a line that contains ': ')")
            if stage not in ("idea", None) and not log:
                bad(f"stage {stage} needs the gate decisions that got it there in decision_log")
            if stage in ENDED and not status.get("reason"):
                bad(f"a {stage} idea records why in status.reason")
    return out


def index(ideas: dict[str, dict[str, Any]]) -> str:
    """INDEX.md: every idea by stage, generated; never edited by hand."""
    lines = ["# Idea bank index", "",
             "Generated by `research/idea-bank/bank.py index`; do not edit by hand. Each idea is",
             "one file in this folder; the format is in [docs/research-loop.md](../../docs/research-loop.md).", ""]
    counts = {s: sum((i.get("status") or {}).get("stage") == s for i in ideas.values()) for s in STAGES}
    lines += ["| " + " | ".join(STAGES) + " |", "|" + "---|" * len(STAGES),
              "| " + " | ".join(str(counts[s]) for s in STAGES) + " |", ""]
    for stage in STAGES:
        rows = [(stem, i) for stem, i in ideas.items() if (i.get("status") or {}).get("stage") == stage]
        if not rows:
            continue
        lines += [f"## {stage}", "", "| Idea | Author | Since | Lineage | Last decision |", "|---|---|---|---|---|"]
        for stem, i in sorted(rows, key=lambda r: str((r[1].get("status") or {}).get("since")), reverse=True):
            status = i.get("status") or {}
            lineage = ", ".join(f"{e.get('relation')} of [{e.get('idea')}]({e.get('idea')}.yaml)"
                                for e in i.get("lineage") or []) or "new"
            last = (status.get("decision_log") or ["—"])[-1]
            if stage in ENDED:
                last = f"{status.get('reason')}"
            lines.append(f"| [{i.get('title', stem)}]({stem}.yaml) | {i.get('author')} | {status.get('since')} "
                         f"| {lineage} | {str(last).replace('|', '/')} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("validate", "index"))
    p.add_argument("--dir", type=Path, default=IDEAS)
    p.add_argument("--check", action="store_true", help="with index: fail if INDEX.md is out of date")
    a = p.parse_args(argv)
    ideas = load(a.dir)
    found = problems(ideas)
    for line in found:
        print(line, file=sys.stderr)
    if found:
        return 1
    if a.command == "validate":
        print(f"{len(ideas)} ideas valid")
        return 0
    text = index(ideas)
    target = a.dir / "INDEX.md"
    if a.check:
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        if current.replace("\r\n", "\n") != text:
            print("INDEX.md is out of date: run `uv run python bank.py index`", file=sys.stderr)
            return 1
        return 0
    target.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {target} ({len(ideas)} ideas)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
