# Idea bank

One YAML file per strategy idea, named `<id>.yaml`. The format, the meaning of every
field and the rules for changing them are in [docs/research-loop.md](../../docs/research-loop.md);
[INDEX.md](INDEX.md) lists every idea by stage and is generated, never edited by hand.

- Validate: `cd research/idea-bank && uv run python bank.py validate`
- Rebuild the index: `uv run python bank.py index` (CI fails if it is out of date)

New ideas and changes go through PRs like code. `author` is set once and never changed;
`goals` are fixed before an idea's first test and never rewritten to fit a result.
