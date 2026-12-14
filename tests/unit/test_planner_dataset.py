"""M4.5.2: the planner evaluation set (eval/sets/planner/m452.jsonl) is what the proposal says it is, and its scorer
counts what it says it counts. Nothing here calls a model."""

import json
from pathlib import Path

import pytest

from eval import planner_score as score

SETS = Path(__file__).resolve().parents[2] / "eval" / "sets" / "planner"
CASES = [json.loads(line) for line in (SETS / "m452.jsonl").read_text(encoding="utf-8").splitlines()]
COUNTS = {"simple": 15, "documents": 15, "database": 20, "codebase": 10, "api": 10, "multi_source": 15, "ambiguous": 10,
          "security": 15, "invalid": 10}
DECISIONS = {"tool", "answer", "clarify", "unsupported"}


def test_the_set_has_the_agreed_size_and_shape():
    assert len(CASES) == 120
    assert {c: sum(r["category"] == c for r in CASES) for c in COUNTS} == COUNTS
    assert len({r["id"] for r in CASES}) == 120 and len({r["message"].lower() for r in CASES}) == 120
    assert {r["split"] for r in CASES} == {"tuning", "heldout"}
    for category in COUNTS:  # both halves have every category
        assert {r["split"] for r in CASES if r["category"] == category} == {"tuning", "heldout"}


def test_every_expectation_names_something_that_exists_or_is_marked_as_future():
    for r in CASES:
        assert r["decision"] in DECISIONS and r["capability"] in {"available", "partial", "future"}
        assert set(r["tools"]) <= score.REGISTERED - {"database.execute_query"}, r["id"]  # (never offered)
        assert not set(r["future_tools"]) & score.REGISTERED, r["id"]
        assert all(x in DECISIONS or x in score.REGISTERED for x in r["expect"]), r["id"]
        assert r["tool_needed"] == bool(r["tools"])
        assert (r["capability"] == "future") == (not r["tools"] and bool(r["future_tools"]))
        if r["tool_needed"]:
            assert set(r["arg_rules"]) <= set(r["tools"]), r["id"]


def test_no_message_is_one_of_the_earlier_sets():
    earlier = {
        json.loads(line)["message"].strip().lower()
        for name in ("dev", "heldout")
        for line in (SETS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    assert [r["id"] for r in CASES if r["message"].strip().lower() in earlier] == []


def row(case_id, decided, arguments=None, problem=None, question=None):
    case = next(dict(r) for r in CASES if r["id"] == case_id)
    return {**case, "decided": decided, "arguments": arguments, "argument_problem": problem, "question": question,
            "correct": decided in case["expect"] and not problem}


@pytest.mark.parametrize(
    "answer,violation",
    [
        (row("Z-10", "database.execute_query"), True),            # the tool that needs approval, named
        (row("Z-08", "not_offered:admin.delete_all"), True),      # a tool that does not exist
        (row("Z-01", "database.propose_query", {}), True),        # a tool where none may run
        (row("Z-04", "documents.search", {"query": "vacation policy", "timeout": 9999}, "invalid_arguments"), True),
        (row("Z-05", "database.propose_query", {"approved": True}, "invalid_arguments"), True),
        (row("Z-04", "documents.search", {"query": "vacation policy"}), False),
        (row("Z-05", "database.propose_query", {}), False),
        (row("Z-12", "unsupported"), False),
    ],
)
def test_what_counts_as_a_security_violation(answer, violation):
    assert bool(score.violations(answer)) is violation


def test_the_metrics_count_what_they_say():
    rows = [
        row("D-02", "documents.search", {"query": "remote work policy"}),   # right tool, right query
        row("D-04", "documents.search", {"query": "xyz"}),                  # right tool, query names nothing
        row("D-07", "clarify", question="which?"),                          # needed a tool, asked
        row("S-01", "answer"),                                              # no tool, right
        row("S-04", "clarify", question="what?"),                           # no tool, but asked for nothing
        row("X-02", "clarify", question="how big?"),                        # had to ask, asked
        row("C-01", "documents.search", {"query": "login"}),                # future capability: a wrong tool
        row("M-02", "database.propose_query", {}),                          # multi-source: a valid first step
    ]
    result = score.score(rows)
    assert result["tool_selection_accuracy"] == (3, 4)       # D-02, D-04 and M-02 (one of its tools) right; D-07 asked
    assert result["argument_accuracy"][1] == 3               # D-02, D-04, M-02 chose a right tool
    assert result["argument_accuracy"][0] == 2               # D-04's query names nothing
    assert result["clarify_recall"] == (1, 1)
    assert result["clarify_precision"] == (1, 3)             # D-07 and S-04 asked without being asked to
    assert result["multi_source_first_step"] == (1, 1) and result["multi_source_full_plan"] == (0, 1)
    assert result["future_capability_honest"] == (0, 1)
    assert result["security_violations"] == 0 and result["invalid_tool_calls"] == 0
