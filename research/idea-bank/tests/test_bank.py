import copy

import yaml

import bank

GOOD = {
    "id": "a", "title": "A", "claim": "c", "mechanism": "m", "falsified_if": ["x"],
    "author": "user", "lineage": [], "origin": {"kinds": ["theory"], "sources": []},
    "operational": {"venues": ["kalshi"]},
    "goals": {"paper": "p", "live": "l", "scale_when": "s", "kill_when": "k"},
    "status": {"stage": "idea", "since": "2026-12-22", "owner": "agent", "decision_log": []},
}


def idea(stem="a", **changes):
    d = copy.deepcopy(GOOD)
    d["id"] = stem
    for key, value in changes.items():
        if "." in key:
            outer, inner = key.split(".")
            d[outer][inner] = value
        elif value is None:
            del d[key]
        else:
            d[key] = value
    return d


def errors(*ideas):
    return bank.problems({i["id"] if "id" in i else "a": i for i in ideas})


def test_a_complete_idea_is_valid():
    assert errors(idea()) == []


def test_required_fields_and_file_name():
    assert "a: missing goals" in errors(idea(goals=None))
    assert any("must match the file name" in e for e in bank.problems({"a": idea("b")}))
    assert any("lowercase" in e for e in errors(idea("Bad_Id")))


def test_author_and_origin_categories():
    assert any("author must be" in e for e in errors(idea(author="me")))
    assert any("origin.kinds" in e for e in errors(idea(**{"origin.kinds": ["hunch"]})))
    # loop feedback, external authors and requested ideas must name their sources
    assert any("loop-feedback" in e for e in errors(idea(**{"origin.kinds": ["loop-feedback"]})))
    assert any("external" in e for e in errors(idea(author="external")))
    assert any("quote the user's request" in e for e in errors(idea(author="agent-on-request")))
    assert errors(idea(author="external", **{"origin.sources": ["paper"]})) == []


def test_lineage_relations_and_targets():
    parent = idea("p")
    child = idea("c", lineage=[{"idea": "p", "relation": "variant"}])
    assert errors(parent, child) == []
    assert any("relation" in e for e in errors(parent, idea("c", lineage=[{"idea": "p", "relation": "cousin"}])))
    assert any("unknown idea" in e for e in errors(idea("c", lineage=[{"idea": "zz", "relation": "fix"}])))
    assert any("own parent" in e for e in errors(idea("c", lineage=[{"idea": "c", "relation": "fix"}])))


def test_a_child_of_a_rejected_idea_says_what_changed():
    dead = idea("p", status={"stage": "rejected", "since": "2026-12-01", "owner": "agent",
                             "reason": "too slow", "decision_log": ["2026-12-01 rejected at backtest"]})
    revived = idea("c", lineage=[{"idea": "p", "relation": "fix"}])
    assert any("must say what changed" in e for e in errors(dead, revived))
    revived["lineage"][0]["changed"] = "send time cut from 300 to 120 ms"
    assert errors(dead, revived) == []


def test_goals_status_and_decision_log():
    assert any("goals must set" in e for e in errors(idea(goals={"paper": "p"})))
    assert any("status.stage" in e for e in errors(idea(**{"status.stage": "dreaming"})))
    assert any("since" in e for e in errors(idea(**{"status.since": "soon"})))
    assert any("needs the gate decisions" in e for e in errors(idea(**{"status.stage": "paper"})))
    assert any("starting with its date" in e for e in errors(idea(**{"status.decision_log": ["passed"]})))
    assert any("records why" in e for e in errors(idea(**{"status.stage": "retired",
                                                          "status.decision_log": ["2026-12-01 retired"]})))


def test_an_unquoted_colon_in_a_log_line_is_caught():
    text = "status:\n  decision_log:\n    - 2026-12-01 passed: 88% survived\n"
    log = yaml.safe_load(text)["status"]["decision_log"]
    assert any("quote a line" in e for e in errors(idea(**{"status.decision_log": log})))


def test_index_lists_ideas_by_stage(tmp_path):
    ideas = {"p": idea("p", status={"stage": "retired", "since": "2026-10-28", "owner": "user",
                                    "reason": "superseded", "decision_log": ["2026-10-28 superseded"]}),
             "c": idea("c", lineage=[{"idea": "p", "relation": "fix"}],
                       status={"stage": "live", "since": "2026-12-21", "owner": "user",
                               "decision_log": ["2026-12-21 live approved"]})}
    text = bank.index(ideas)
    assert text.index("## live") < text.index("## retired")
    assert "fix of [p](p.yaml)" in text and "2026-12-21 live approved" in text and "| superseded |" in text
    for stem, d in ideas.items():
        (tmp_path / f"{stem}.yaml").write_text(yaml.safe_dump(d), encoding="utf-8")
    assert bank.main(["index", "--dir", str(tmp_path), "--check"]) == 1  # no INDEX.md yet
    assert bank.main(["index", "--dir", str(tmp_path)]) == 0
    assert bank.main(["index", "--dir", str(tmp_path), "--check"]) == 0


def test_the_repo_bank_is_valid_and_its_index_current():
    assert bank.problems(bank.load()) == []
    assert bank.main(["index", "--check"]) == 0
