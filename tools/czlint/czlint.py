"""czlint: repository rules from AGENTS.md and docs/design-principles.md, checked statically.

Run from anywhere inside the repo: `uv run --project tools/czlint czlint`.
Exit 0 when clean, 1 with one line per problem.

Every exception lives in tools/czlint/allowlist.toml, so loosening a rule shows in the diff. There is no
inline way to silence a rule, and the allowlist pins exact counts, so a new violation in an
allowlisted file still fails, and a fixed one makes its entry stale (which also fails).
"""
from __future__ import annotations

import argparse
import ast
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

WORKFLOW = ".github/workflows/broker.yml"
ALLOWLIST = "tools/czlint/allowlist.toml"
CHECK_MODES = {"basic", "standard", "strict", "recommended", "all"}
ALLOWED_EXCLUDES = {"tests", ".venv", "build", "dist"}
REQUIRED_STEPS = ("uv sync --locked", "uv run pytest -q", "uv run basedpyright")
LF_SUFFIXES = (".sh", ".service", ".timer")
CZQUANT = "packages/czquant"
RUFF_CONFIG = "ruff.toml"
STRICT_MODES = {"standard", "strict", "recommended", "all"}
STRICT_REPORTS = ("reportUnusedVariable", "reportUnusedImport", "reportUnnecessaryTypeIgnoreComment")

RULES = {
    "CZ001": "projects match the CI matrix, reports have a project, and commands stay out of root scripts/",
    "CZ002": "CI runs the required test steps and the czlint job",
    "CZ003": "a project's basedpyright config may not narrow or weaken checking",
    "CZ004": "every project commits a uv.lock and has a tests/ folder",
    "CZ005": "a project never imports another project's modules",
    "CZ006": "sys.path edits never point at another project",
    "CZ007": "code outside czquant uses only czquant's public interface",
    "CZ008": "deploy scripts and units have LF line endings, kept by .gitattributes",
    "CZ009": "every lint/type suppression names its code and is allowlisted",
    "CZ010": "allowlist entries match exactly what is in the code",
    "CZ011": "ruff has one config, ruff.toml at the root, and CI runs it",
    "CZ012": "active projects keep the strict settings: basedpyright standard on tests too, deptry in CI",
    "CZ013": "only czquant records fills, settlements, corrections and order outcomes",
    "CZ014": "orders reach a venue only through a broker: no order calls or mutating HTTP outside czquant",
    "CZ015": "the ledger is czquant's: no sqlite3 or accounting.sqlite3 outside czquant",
    "CZ016": "money in orders is a decimal string: no floats in broker calls or order fields",
}


@dataclass(frozen=True, order=True)
class Problem:
    rule: str
    path: str
    line: int
    message: str
    key: str = ""  # extra allowlist key (the suppression code for CZ009)

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.rule} {self.message}"


# -- repository model ----------------------------------------------------------------------

class Repo:
    def __init__(self, root: Path, files: list[str] | None = None):
        self.root = root
        self.files = files if files is not None else tracked(root)
        self.projects = sorted(str(PurePosixPath(f).parent) for f in self.files
                               if PurePosixPath(f).name == "pyproject.toml" and "/" in f
                               and not f.startswith("tools/czlint/tests/"))
        self.modules = {p: local_modules(self, p) for p in self.projects}

    def text(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8", errors="replace")

    def project_of(self, path: str) -> str | None:
        best = None
        for p in self.projects:
            if path.startswith(p + "/") and (best is None or len(p) > len(best)):
                best = p
        return best

    def python_files(self) -> Iterable[str]:
        return (f for f in self.files if f.endswith(".py"))


def git() -> str:
    path = shutil.which("git")
    if path is None:
        raise RuntimeError("git is not on PATH")
    return path


def tracked(root: Path) -> list[str]:
    out = subprocess.run([git(), "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    return [f for f in out.decode().split("\0") if f and (root / f).is_file()]


def local_modules(repo: Repo, project: str) -> set[str]:
    """Top-level importable names a project defines: root modules/packages and src/ packages."""
    names: set[str] = set()
    for f in repo.files:
        if not f.startswith(project + "/"):
            continue
        parts = list(PurePosixPath(f[len(project) + 1:]).parts)
        if parts[:1] == ["src"] and len(parts) >= 2:
            parts = parts[1:]
        if parts[0] in ("tests", ".venv"):
            continue
        if len(parts) == 1 and parts[0].endswith(".py"):
            names.add(parts[0][:-3])
        elif len(parts) >= 2 and (parts[-1].endswith(".py")):
            names.add(parts[0])
    names.discard("conftest")
    return names


# -- CZ001 / CZ002: CI coverage -----------------------------------------------------------

def check_ci(repo: Repo) -> list[Problem]:
    try:
        wf = yaml.safe_load(repo.text(WORKFLOW)) or {}
    except (OSError, yaml.YAMLError) as e:
        return [Problem("CZ002", WORKFLOW, 0, f"cannot read the workflow: {e}")]
    jobs: dict[str, Any] = wf.get("jobs") or {}
    problems: list[Problem] = []
    matrix: list[str] = []
    test_job = None
    for path in repo.files:
        if path == "scripts" or path.startswith("scripts/"):
            problems.append(Problem("CZ001", path, 0, "move the command to its owning component"))
        if path.startswith("reports/") and path.endswith(".py") and not repo.project_of(path):
            problems.append(Problem("CZ001", path, 0, "report code must belong to a tested project"))
    for job in jobs.values():
        entries = ((job.get("strategy") or {}).get("matrix") or {}).get("project")
        if entries:
            matrix, test_job = [str(e) for e in entries], job
    for p in repo.projects:
        if p not in matrix:
            problems.append(Problem("CZ001", p, 0, "is a project but is not in the CI matrix"))
    for m in matrix:
        if m not in repo.projects:
            problems.append(Problem("CZ001", WORKFLOW, 0, f"matrix entry {m} is not a project"))
    runs = [str(s.get("run", "")).strip() for s in (test_job or {}).get("steps") or []]
    for step in REQUIRED_STEPS:
        if step not in runs:
            problems.append(Problem("CZ002", WORKFLOW, 0, f"the test job must run `{step}`"))
    if test_job is not None and (test_job.get("continue-on-error") or
                                 any(s.get("continue-on-error") for s in test_job.get("steps") or [])):
        problems.append(Problem("CZ002", WORKFLOW, 0, "test steps may not continue on error"))
    lint = [j for j in jobs.values() if any("czlint" in str(s.get("run", "")) for s in j.get("steps") or [])]
    if not lint:
        problems.append(Problem("CZ002", WORKFLOW, 0, "no job runs czlint"))
    elif any(j.get("continue-on-error") or any(s.get("continue-on-error") for s in j.get("steps") or [])
             for j in lint):
        problems.append(Problem("CZ002", WORKFLOW, 0, "the czlint job may not continue on error"))
    if "pull_request" not in str(wf.get("on", wf.get(True, ""))):
        problems.append(Problem("CZ002", WORKFLOW, 0, "the workflow must run on pull_request"))
    return problems


# -- CZ003 / CZ004: project configuration -------------------------------------------------

def inside(project: str, entry: str) -> bool:
    joined = PurePosixPath(project) / entry
    parts: list[str] = []
    for part in joined.parts:
        if part == "..":
            if not parts:
                return False
            parts.pop()
        elif part != ".":
            parts.append(part)
    resolved = "/".join(parts)
    return resolved == project or resolved.startswith(project + "/")


def check_projects(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    for p in repo.projects:
        path = f"{p}/pyproject.toml"
        cfg = tomllib.loads(repo.text(path)).get("tool", {}).get("basedpyright")
        if cfg is None:
            problems.append(Problem("CZ003", path, 0, "has no [tool.basedpyright] section"))
        else:
            mode = cfg.get("typeCheckingMode", "standard")
            if mode not in CHECK_MODES:
                problems.append(Problem("CZ003", path, 0, f"typeCheckingMode {mode!r} is below basic"))
            include = cfg.get("include")
            if include is not None and "." not in include:
                problems.append(Problem("CZ003", path, 0, f"include {include} narrows checking to part of the project"))
            for key in ("include", "extraPaths"):
                for entry in cfg.get(key) or []:
                    if not inside(p, entry):
                        problems.append(Problem("CZ003", path, 0, f"{key} entry {entry!r} points outside the project"))
            for entry in cfg.get("exclude") or []:
                if entry.strip("/") not in ALLOWED_EXCLUDES:
                    problems.append(Problem("CZ003", path, 0, f"exclude entry {entry!r} hides project code"))
            for key, value in cfg.items():
                if key.startswith("report") and value in (False, "none"):
                    problems.append(Problem("CZ003", path, 0, f"{key} = {value!r} switches a check off"))
        if f"{p}/uv.lock" not in repo.files:
            problems.append(Problem("CZ004", p, 0, "has no committed uv.lock"))
        if not any(f.startswith(f"{p}/tests/") for f in repo.files):
            problems.append(Problem("CZ004", p, 0, "has no tests/ folder"))
    return problems


# -- CZ005 / CZ006 / CZ007: imports and private access ------------------------------------

def parse(repo: Repo, path: str) -> ast.Module | None:
    try:
        return ast.parse(repo.text(path), filename=path)
    except SyntaxError:
        return None


def imported_roots(tree: ast.Module) -> Iterable[tuple[str, int]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split(".")[0], node.lineno


def is_broker(node: ast.expr) -> bool:
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return name.lstrip("_").lower().endswith("broker")


def check_code(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    names = {p.rsplit("/", 1)[-1] for p in repo.projects}
    for path in repo.python_files():
        project = repo.project_of(path)
        tree = parse(repo, path)
        if tree is None:
            continue
        if project is not None and project != CZQUANT:
            own = repo.modules[project]
            others = {m: q for q, mods in repo.modules.items() if q != project for m in mods}
            for root, line in imported_roots(tree):
                if root not in own and root in others and root != "czquant":
                    problems.append(Problem("CZ005", path, line, f"imports {root!r} from {others[root]}"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("insert", "append", "extend")
                    and ast.unparse(node.func.value) == "sys.path" and project is not None):
                own_name = project.rsplit("/", 1)[-1]
                for const in ast.walk(node):
                    if isinstance(const, ast.Constant) and isinstance(const.value, str):
                        hit = [n for n in names if n != own_name and n in PurePosixPath(const.value).parts]
                        if hit:
                            problems.append(Problem("CZ006", path, node.lineno, f"sys.path points at project {hit[0]}"))
            if path.startswith(CZQUANT + "/"):
                continue
            if (isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__")
                    and is_broker(node.value)):
                problems.append(Problem("CZ007", path, node.lineno, f"uses private broker member {node.attr}"))
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "czquant":
                for a in node.names:
                    if a.name.startswith("_"):
                        problems.append(Problem("CZ007", path, node.lineno, f"imports private czquant name {a.name}"))
            if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
                base = ast.unparse(node.value)
                if base == "czquant" or base.startswith("czquant."):
                    problems.append(Problem("CZ007", path, node.lineno, f"uses private czquant name {base}.{node.attr}"))
    return problems


# -- CZ013 - CZ016: the broker owns orders, bookkeeping and the ledger --------------------
# Static tripwires: they catch the direct, named forms. czquant's venue clients also refuse
# order calls at runtime unless a live adapter makes them.

BOOKKEEPING = {"fill", "settle", "correct", "acknowledge", "finish"}
ORDER_CALLS = {"create_order", "cancel_order", "amend_order", "batch_create_orders", "batch_cancel_orders"}
HTTP_WRITES = {"post", "put", "patch", "delete"}
REQUEST_CALLS = {"request", "_request", "private", "send"}
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
BROKER_ORDER_CALLS = {"submit", "check", "record_basket", "amend"}
ORDER_FIELDS = re.compile(r"^(yes_|no_)?(price|limit_price|fee|fees|count)$")


def is_test(path: str) -> bool:
    return "/tests/" in path or PurePosixPath(path).name.startswith(("test_", "conftest"))


def has_float(node: ast.AST) -> bool:
    return any((isinstance(n, ast.Constant) and isinstance(n.value, float))
               or (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "float")
               for n in ast.walk(node))


def check_broker_rules(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    for path in repo.python_files():
        if path.startswith((CZQUANT + "/", "tools/czlint/")) or is_test(path):
            continue
        tree = parse(repo, path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                if any(m.split(".")[0] == "sqlite3" for m in mods):
                    problems.append(Problem("CZ015", path, node.lineno, "imports sqlite3"))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "accounting.sqlite3" in node.value:
                problems.append(Problem("CZ015", path, node.lineno, "names the ledger file"))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if (isinstance(key, ast.Constant) and isinstance(key.value, str)
                            and ORDER_FIELDS.match(key.value) and has_float(value)):
                        problems.append(Problem("CZ016", path, value.lineno, f"order field {key.value!r} is a float"))
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            name, receiver = node.func.attr, node.func.value
            if name in BOOKKEEPING and is_broker(receiver):
                problems.append(Problem("CZ013", path, node.lineno, f"calls broker.{name}; only czquant records that"))
            elif name in ORDER_CALLS:
                problems.append(Problem("CZ014", path, node.lineno, f"calls {name}; submit through a broker"))
            elif name in HTTP_WRITES and not isinstance(receiver, ast.Constant):
                problems.append(Problem("CZ014", path, node.lineno, f"sends an HTTP {name.upper()}"))
            elif (name in REQUEST_CALLS and node.args and isinstance(node.args[0], ast.Constant)
                    and str(node.args[0].value).upper() in MUTATING):
                problems.append(Problem("CZ014", path, node.lineno, f"sends an HTTP {str(node.args[0].value).upper()}"))
            elif name in BROKER_ORDER_CALLS and is_broker(receiver):
                if any(has_float(a) for a in [*node.args, *(k.value for k in node.keywords)]):
                    problems.append(Problem("CZ016", path, node.lineno, f"passes a float to broker.{name}"))
    return problems


# -- CZ011 / CZ012: ruff and the strict bar for active projects --------------------------

def ruff_excludes(repo: Repo) -> list[str]:
    if RUFF_CONFIG not in repo.files:
        return []
    return [e.strip("/") for e in tomllib.loads(repo.text(RUFF_CONFIG)).get("extend-exclude", [])]


def active_projects(repo: Repo) -> list[str]:
    """Strategies and packages that ruff checks: not listed in ruff.toml's extend-exclude."""
    excluded = ruff_excludes(repo)
    return [p for p in repo.projects if p.startswith(("strategies/", "packages/"))
            and not any(p == e or p.startswith(e + "/") for e in excluded)]


def check_ruff_and_strict(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    if RUFF_CONFIG not in repo.files:
        problems.append(Problem("CZ011", RUFF_CONFIG, 0, "the repo-wide ruff config is missing"))
    for f in repo.files:
        name = PurePosixPath(f).name
        if name in ("ruff.toml", ".ruff.toml") and f != RUFF_CONFIG:
            problems.append(Problem("CZ011", f, 0, "a second ruff config; use the root ruff.toml"))
        if name == "pyproject.toml" and "ruff" in tomllib.loads(repo.text(f)).get("tool", {}):
            problems.append(Problem("CZ011", f, 0, "has [tool.ruff]; ruff is configured only in the root ruff.toml"))
    workflow = repo.text(WORKFLOW) if WORKFLOW in repo.files or (repo.root / WORKFLOW).exists() else ""
    if not re.search(r"run:\s*uvx ruff@[\w.]+ check \.\s*$", workflow, re.M):
        problems.append(Problem("CZ011", WORKFLOW, 0, "CI must run `uvx ruff@<version> check .`"))
    for p in active_projects(repo):
        path = f"{p}/pyproject.toml"
        data = tomllib.loads(repo.text(path))
        cfg = data.get("tool", {}).get("basedpyright") or {}
        if cfg.get("typeCheckingMode", "standard") not in STRICT_MODES:
            problems.append(Problem("CZ012", path, 0, "active project: typeCheckingMode must be standard or stricter"))
        if "tests" in [e.strip("/") for e in cfg.get("exclude") or []]:
            problems.append(Problem("CZ012", path, 0, "active project: basedpyright must check tests/ too"))
        for report in STRICT_REPORTS:
            if cfg.get(report) != "error":
                problems.append(Problem("CZ012", path, 0, f"active project: {report} must be \"error\""))
        dev = " ".join(str(d) for d in data.get("dependency-groups", {}).get("dev", []))
        if "deptry" not in dev:
            problems.append(Problem("CZ012", path, 0, "active project: deptry must be a dev dependency"))
        if f'"{p}"' not in workflow or "uv run deptry ." not in workflow:
            problems.append(Problem("CZ012", WORKFLOW, 0, f"CI must run deptry for active project {p}"))
    return problems


# -- CZ008: line endings ------------------------------------------------------------------

def check_line_endings(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    for f in repo.files:
        if f.endswith(LF_SUFFIXES) and b"\r" in (repo.root / f).read_bytes():
            problems.append(Problem("CZ008", f, 0, "contains CR line endings"))
    attrs = repo.text(".gitattributes") if ".gitattributes" in repo.files else ""
    for suffix in LF_SUFFIXES:
        if not re.search(rf"^\*{re.escape(suffix)}\s+.*eol=lf", attrs, re.M):
            problems.append(Problem("CZ008", ".gitattributes", 0, f"must keep `*{suffix} text eol=lf`"))
    return problems


# -- CZ009: suppressions ------------------------------------------------------------------

SUPPRESSION = re.compile(r"#\s*(?:(noqa)\b(?::\s*([A-Z0-9, ]+))?|(type|pyright):\s*ignore\b(?:\[([\w, -]+)\])?)")


def check_suppressions(repo: Repo) -> list[Problem]:
    problems: list[Problem] = []
    for path in repo.python_files():
        for n, line in enumerate(repo.text(path).splitlines(), 1):
            for m in SUPPRESSION.finditer(line):
                kind = m.group(1) or m.group(3)
                codes = (m.group(2) or m.group(4) or "").replace(" ", "")
                if not codes:
                    problems.append(Problem("CZ009", path, n, f"bare `{kind}` suppression: name the code"))
                    continue
                for code in codes.split(","):
                    if code:
                        problems.append(Problem("CZ009", path, n, f"suppresses {kind}:{code}", key=f"{kind}:{code}"))
    return problems


# -- allowlist ----------------------------------------------------------------------------

def load_allowlist(repo: Repo) -> tuple[list[dict[str, Any]], list[Problem]]:
    if ALLOWLIST not in repo.files and not (repo.root / ALLOWLIST).exists():
        return [], []
    data = tomllib.loads(repo.text(ALLOWLIST))
    entries, problems = data.get("allow", []), []
    for i, e in enumerate(entries):
        missing = [k for k in ("rule", "path", "count", "reason", "owner", "added") if not e.get(k)]
        if missing:
            problems.append(Problem("CZ010", ALLOWLIST, 0, f"entry {i + 1} lacks {', '.join(missing)}"))
        elif e["rule"] not in RULES or e["rule"] == "CZ010":
            problems.append(Problem("CZ010", ALLOWLIST, 0, f"entry {i + 1} names unknown rule {e['rule']}"))
    return entries, problems


def apply_allowlist(found: list[Problem], entries: list[dict[str, Any]]) -> list[Problem]:
    counts = Counter((p.rule, p.path, p.key) for p in found)
    allowed: set[tuple[str, str, str]] = set()
    problems: list[Problem] = []
    for e in entries:
        if not all(e.get(k) for k in ("rule", "path", "count")):
            continue
        k = (e["rule"], e["path"], e.get("key", ""))
        have = counts.get(k, 0)
        if have != e["count"]:
            what = f"{e['rule']} {e['path']}" + (f" {e['key']}" if e.get("key") else "")
            problems.append(Problem("CZ010", ALLOWLIST, 0,
                                    f"{what}: allowlist says {e['count']}, code has {have}; update the entry"))
        allowed.add(k)
    problems += [p for p in found if (p.rule, p.path, p.key) not in allowed]
    return problems


def run(root: Path, files: list[str] | None = None) -> list[Problem]:
    repo = Repo(root, files)
    found = (check_ci(repo) + check_projects(repo) + check_code(repo)
             + check_line_endings(repo) + check_suppressions(repo) + check_ruff_and_strict(repo) + check_broker_rules(repo))
    entries, bad = load_allowlist(repo)
    return sorted(set(bad + apply_allowlist(found, entries)))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="czlint", description=(__doc__ or "czlint").splitlines()[0])
    ap.add_argument("--root", type=Path, help="repository root (default: git toplevel)")
    ap.add_argument("--rules", action="store_true", help="list the rules and exit")
    args = ap.parse_args(argv)
    if args.rules:
        for code, text in RULES.items():
            print(f"{code}  {text}")
        return 0
    root = args.root or Path(subprocess.run([git(), "rev-parse", "--show-toplevel"], capture_output=True,
                                            text=True, check=True).stdout.strip())
    problems = run(root)
    for p in problems:
        print(p, file=sys.stderr)
    print(f"czlint: {len(problems)} problem(s)" if problems else "czlint: clean")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
