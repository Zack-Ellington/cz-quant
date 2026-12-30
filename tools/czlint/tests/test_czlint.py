"""Each rule fires on a minimal fake repo and stays quiet once fixed or allowlisted."""
from __future__ import annotations

from pathlib import Path

import czlint

NOQA = "# no" + "qa"  # split so this file holds no real suppression
IGNORE = "# type" + ": ignore"

WORKFLOW = """name: ci
on: [push, pull_request]
jobs:
  czlint:
    runs-on: ubuntu-latest
    steps:
      - run: uv run --locked --project tools/czlint czlint
  ruff:
    steps:
      - run: uvx ruff@0.17.8 check .
  tests:
    strategy:
      matrix:
        project:
{entries}
    steps:
      - run: uv sync --locked
      - run: uv run pytest -q
      - run: uv run basedpyright
      - if: contains(fromJSON('[{quoted}]'), matrix.project)
        run: uv run deptry .
"""
PYPROJECT = ('[project]\nname = "x"\n\n[dependency-groups]\ndev = ["deptry"]\n\n[tool.basedpyright]\n'
             'typeCheckingMode = "standard"\nexclude = [".venv"]\nreportUnusedVariable = "error"\n'
             'reportUnusedImport = "error"\nreportUnnecessaryTypeIgnoreComment = "error"\n')
RUFF = 'extend-exclude = ["research"]\n'
ATTRS = "*.sh text eol=lf\n*.service text eol=lf\n*.timer text eol=lf\n"


def project(name: str, **files: str) -> dict[str, str]:
    out = {f"{name}/pyproject.toml": PYPROJECT, f"{name}/uv.lock": "", f"{name}/tests/test_x.py": ""}
    out.update({f"{name}/{k.replace('__', '/')}": v for k, v in files.items()})
    return out


def repo(tmp_path: Path, files: dict[str, str], matrix: list[str] | None = None, allow: str = "") -> list[str]:
    projects = sorted({f.rsplit("/pyproject.toml", 1)[0] for f in files if f.endswith("/pyproject.toml")})
    entries = "\n".join(f"          - {p}" for p in (projects if matrix is None else matrix))
    quoted = ", ".join(f'"{p}"' for p in projects)
    files = {".github/workflows/broker.yml": WORKFLOW.format(entries=entries, quoted=quoted),
             ".gitattributes": ATTRS, "ruff.toml": RUFF, **files}
    if allow:
        files[czlint.ALLOWLIST] = allow
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(text.encode())
    return [str(p) for p in czlint.run(tmp_path, list(files))]


def rules(problems: list[str]) -> list[str]:
    return [p.split(": ", 1)[1].split()[0] for p in problems]


def test_clean_repo(tmp_path: Path) -> None:
    assert repo(tmp_path, project("strategies/a", **{"main.py": "import json\n"})) == []


def test_project_missing_from_ci_and_stale_matrix_entry(tmp_path: Path) -> None:
    problems = repo(tmp_path, project("strategies/a"), matrix=["strategies/gone"])
    assert rules(problems) == ["CZ001", "CZ001"]


def test_command_ownership(tmp_path: Path) -> None:
    files = project("reports/comparison", **{"dashboard.py": "pass\n"})
    files.update({"scripts/trial/archive.sh": "", "reports/loose/export.py": "", "reports/README.md": ""})
    problems = repo(tmp_path, files)
    assert rules(problems) == ["CZ001", "CZ001"]
    assert problems[0].startswith("reports/loose/export.py:")
    assert problems[1].startswith("scripts/trial/archive.sh:")


def test_required_steps_and_lint_job(tmp_path: Path) -> None:
    files = project("strategies/a")
    files[".github/workflows/broker.yml"] = "on: [pull_request]\njobs:\n  t:\n    strategy:\n      matrix:\n        project: [strategies/a]\n    steps:\n      - run: uv run pytest -q\n        continue-on-error: true\n"
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / ".gitattributes").write_text(ATTRS)
    (tmp_path / "ruff.toml").write_text(RUFF)
    found = [str(p) for p in czlint.run(tmp_path, [*files, ".gitattributes", "ruff.toml"])]
    assert any("uv sync --locked" in p for p in found)
    assert any("continue on error" in p for p in found)
    assert any("no job runs czlint" in p for p in found)


def test_basedpyright_cannot_be_narrowed(tmp_path: Path) -> None:
    files = project("research/a")
    files["research/a/pyproject.toml"] = (
        '[tool.basedpyright]\ntypeCheckingMode = "off"\ninclude = ["src/one.py"]\n'
        'extraPaths = ["../b"]\nexclude = ["src"]\nreportAttributeAccessIssue = false\n')
    found = repo(tmp_path, files)
    assert rules(found) == ["CZ003"] * 5


def test_missing_section_lock_and_tests(tmp_path: Path) -> None:
    found = repo(tmp_path, {"research/a/pyproject.toml": "[project]\nname='a'\n"})
    assert sorted(rules(found)) == ["CZ003", "CZ004", "CZ004"]


def test_cross_project_import_and_sys_path(tmp_path: Path) -> None:
    files = {**project("strategies/a", **{"helpers.py": ""}),
             **project("strategies/b", **{"run.py": "import sys\nsys.path.insert(0, '../a')\nfrom helpers import x\nimport json\n"})}
    found = repo(tmp_path, files)
    assert sorted(rules(found)) == ["CZ005", "CZ006"]


def test_own_copy_of_a_shared_name_is_fine(tmp_path: Path) -> None:
    files = {**project("strategies/a", **{"feeds.py": ""}), **project("strategies/b", **{"feeds.py": "", "run.py": "import feeds\n"})}
    assert repo(tmp_path, files) == []


def test_private_czquant_access(tmp_path: Path) -> None:
    code = ("from czquant.broker import _helper\nimport czquant.paper\n"
            "self.broker._closing_quantity({})\nbroker._inventory\nczquant.paper._fill\nobj.__class__\nstore._live(b)\n")
    files = {**project("packages/czquant", **{"src__czquant__broker.py": "self._x = 1\nbroker._y\n"}),
             **project("strategies/a", **{"run.py": code})}
    found = repo(tmp_path, files)
    assert rules(found) == ["CZ007"] * 4


def test_crlf_and_gitattributes(tmp_path: Path) -> None:
    files = {**project("strategies/a"), "deploy/run.sh": "echo\r\n", ".gitattributes": "*.sh text eol=lf\n"}
    found = repo(tmp_path, files)
    assert sorted(rules(found)) == ["CZ008", "CZ008", "CZ008"]


def test_suppressions_need_code_and_allowlist(tmp_path: Path) -> None:
    files = project("strategies/a", **{"run.py": f"import x  {NOQA}\nimport y  {NOQA}: E402\nz = 1  {IGNORE}[operator]\n"})
    found = repo(tmp_path, files)
    assert any("bare" in p for p in found)
    assert sum("suppresses" in p for p in found) == 2


def test_allowlist_pins_exact_counts(tmp_path: Path) -> None:
    files = project("strategies/a", **{"run.py": f"import y  {NOQA}: E402\n"})
    entry = ('[[allow]]\nrule = "CZ009"\npath = "strategies/a/run.py"\nkey = "noqa:E402"\ncount = {n}\n'
             'reason = "test"\nowner = "user"\nadded = "2026-12-24"\n')
    assert repo(tmp_path, files, allow=entry.format(n=1)) == []
    stale = repo(tmp_path, files, allow=entry.format(n=2))
    assert rules(stale) == ["CZ010"] and "says 2, code has 1" in stale[0]


def test_allowlist_entries_need_reason_and_known_rule(tmp_path: Path) -> None:
    allow = '[[allow]]\nrule = "CZ999"\npath = "x"\ncount = 1\nreason = "r"\nowner = "o"\nadded = "d"\n[[allow]]\nrule = "CZ001"\npath = "y"\ncount = 1\n'
    found = repo(tmp_path, project("strategies/a"), allow=allow)
    assert any("unknown rule CZ999" in p for p in found)
    assert any("lacks reason, owner, added" in p for p in found)


def test_rules_listing(capsys) -> None:
    assert czlint.main(["--rules"]) == 0
    assert "CZ001" in capsys.readouterr().out


def test_one_ruff_config_and_ci_runs_it(tmp_path: Path) -> None:
    files = project("strategies/a")
    files["strategies/a/pyproject.toml"] += "\n[tool.ruff]\nline-length = 200\n"
    files["strategies/a/ruff.toml"] = ""
    found = repo(tmp_path, files)
    assert rules(found) == ["CZ011", "CZ011"]


def test_active_projects_keep_the_strict_bar(tmp_path: Path) -> None:
    weak = '[tool.basedpyright]\ntypeCheckingMode = "basic"\nexclude = ["tests", ".venv"]\n'
    files = {**project("strategies/a"), **project("research/r")}
    files["strategies/a/pyproject.toml"] = weak
    files["research/r/pyproject.toml"] = weak  # excluded from ruff, so not active
    found = repo(tmp_path, files)
    assert all(p.startswith("strategies/a/") for p in found if "CZ012" in p)
    assert sum("CZ012" in p for p in found) == 6


def test_only_czquant_does_bookkeeping(tmp_path: Path) -> None:
    code = ("def run(broker, self):\n"
            "    broker.fill('o', '1', '0.5', '0')\n"
            "    self.broker.settle('lot', '1', {})\n"
            "    broker.submit({'price': '0.5'})\n"      # allowed: the public order path
            "    task.finish()\n")                       # not a broker
    files = {**project("strategies/a", **{"main.py": code}),
             "packages/czquant/src/czquant/x.py": code,
             "strategies/a/tests/test_main.py": code}
    assert sorted(repo(tmp_path, files)) == ["strategies/a/main.py:2: CZ013 calls broker.fill; only czquant records that",
                                            "strategies/a/main.py:3: CZ013 calls broker.settle; only czquant records that"]


def test_orders_go_through_a_broker(tmp_path: Path) -> None:
    code = ("def run(kalshi, http, task):\n"
            "    kalshi.create_order({})\n"
            "    kalshi.request('POST', '/portfolio/events/orders', {})\n"
            "    http.delete('https://x/orders/1')\n"
            "    kalshi.request('GET', '/portfolio/orders')\n"   # reads are fine
            "    task.cancel()\n")                              # asyncio tasks are fine
    found = repo(tmp_path, project("strategies/a", **{"main.py": code}))
    assert [(p.split(":")[1], rules([p])[0]) for p in found] == [("2", "CZ014"), ("3", "CZ014"), ("4", "CZ014")]


def test_ledger_is_czquants(tmp_path: Path) -> None:
    code = "import sqlite3\nPATH = 'runs/accounting.sqlite3'\n"
    files = {**project("strategies/a", **{"study.py": code}), "packages/czquant/src/czquant/store.py": code}
    assert rules(repo(tmp_path, files)) == ["CZ015", "CZ015"]
    allow = ('[[allow]]\nrule = "CZ015"\npath = "strategies/a/study.py"\ncount = 2\n'
             'reason = "read-only study"\nowner = "x"\nadded = "2026-12-25"\n')
    assert repo(tmp_path, files, allow=allow) == []


def test_money_in_orders_is_decimal_strings(tmp_path: Path) -> None:
    code = ("def run(broker, p):\n"
            "    broker.submit({'ticker': 't', 'price': str(p), 'count': '3'})\n"
            "    broker.check({'ticker': 't', 'price': 0.5})\n"
            "    order = {'yes_price': float(p)}\n"
            "    stats = {'apr': float(p)}\n")   # not an order field
    found = repo(tmp_path, project("strategies/a", **{"main.py": code}))
    assert [(p.split(":")[1], rules([p])[0]) for p in found] == [("3", "CZ016"), ("3", "CZ016"), ("4", "CZ016")]
