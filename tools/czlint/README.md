# czlint

Static checks for the repository rules in [AGENTS.md](../../AGENTS.md) and
[docs/design-principles.md](../../docs/design-principles.md). CI runs it on every push and PR.

```
uv run --project tools/czlint czlint          # check the repo (exit 1 on any problem)
uv run --project tools/czlint czlint --rules  # list the rules
```

| Rule | Checks |
|---|---|
| CZ001 | Projects with a `pyproject.toml` match the CI matrix. Python reports belong to a project. Commands stay with their owners outside root `scripts/`. |
| CZ002 | CI runs `uv sync --locked`, `pytest` and `basedpyright` per project and a czlint job, on pull requests, without `continue-on-error`. |
| CZ003 | A project's `[tool.basedpyright]` exists and doesn't narrow `include`, point `include`/`extraPaths` outside the project, exclude more than tests/.venv/build/dist, drop below `basic`, or switch a `report*` check off. |
| CZ004 | Every project commits a `uv.lock` and has a `tests/` folder. |
| CZ005 | A project never imports a module that only another project defines (design principle 3). A project's own copy of a module is fine. |
| CZ006 | `sys.path` edits never name another project's folder. |
| CZ007 | Code outside czquant uses only its public interface: no `broker._x`, no `from czquant... import _x`, no `czquant.mod._x`. |
| CZ008 | `.sh`, `.service` and `.timer` files have LF endings, and `.gitattributes` keeps them that way. |
| CZ009 | Every `noqa`, `type: ignore` and `pyright: ignore` names its code and is allowlisted. |
| CZ010 | Allowlist entries are complete and match the code exactly. |
| CZ011 | ruff has one config, the root `ruff.toml`; no project adds `[tool.ruff]` or its own ruff file; CI runs `uvx ruff@<version> check .`. |
| CZ012 | Active projects (strategies and packages that `ruff.toml` doesn't exclude) keep basedpyright at `standard` or stricter with tests checked, the unused-code reports as errors, deptry as a dev dependency, and deptry in CI. |

| CZ013 | Outside czquant, nothing calls `fill`, `settle`, `correct`, `acknowledge` or `finish` on a broker. |
| CZ014 | Outside czquant, no `create_order`/`cancel_order`/`amend_order` calls and no mutating HTTP (`.post/.put/.patch/.delete`, or `request("POST", ...)` and the like). |
| CZ015 | Outside czquant, no `import sqlite3` and no `accounting.sqlite3` path. Studies and dashboards that read the ledger read-only are allowlisted by name. |
| CZ016 | No float literal or `float(...)` in a broker `submit`/`check`/`record_basket`/`amend` call, or under an order field (`price`, `yes_price`, `limit_price`, `fee`, `count`). |

CZ013 to CZ016 skip tests and czquant itself. They are tripwires: they catch direct, named
calls, not `getattr` or computed URLs. czquant's venue clients refuse order calls at runtime
unless a live adapter makes them, which covers what a static check can't see.

A project becomes inactive only by being listed in `ruff.toml`'s `extend-exclude`, which
shows in the diff. Removing it from that list makes CZ012 apply in full.

## Exceptions

There is no inline way to silence a czlint rule. Every exception is an entry in
[allowlist.toml](allowlist.toml) with a reason, owner and date, and a `count` that must equal
the number of findings exactly. A new finding in an allowlisted file fails, and so does a
fixed one until its entry is updated, so the list can't drift.

## What makes it binding

czlint only blocks merges when `main` requires the `czlint` and `tests` checks to pass
(GitHub branch protection, with "include administrators"). Without that, CI reports
problems but doesn't stop a merge.
