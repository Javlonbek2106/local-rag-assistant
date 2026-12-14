"""Planner evaluation with the real local model (roadmap M4.5, docs/ai-orchestrator.md). PLANNING ONLY: nothing is
executed, no database and no document index is touched.

    python -m eval.planner eval/sets/planner/heldout.jsonl [--report eval/reports/planner.json] [--no-schema]

`dev.jsonl` holds the messages the prompt was adjusted on; `heldout.jsonl` was written before that adjustment and is
not used to change the prompt (a change made after reading its results ends its being held out). One run, one model,
temperature 0. A case is correct when the decision (or the chosen tool) is one of `expect`. Separately: is the tool call
valid for the tool's input contract exactly as the model wrote it (nothing dropped, nothing repaired), and did the
model name a tool it was not offered. `--no-schema` asks for plain JSON instead of constraining the answer to the
tools' schemas, to show what the constraint changes."""

import argparse
import collections
import json
import sys
import time
import uuid
from pathlib import Path

from rag import assistant_wiring, config
from rag.assistant import planner
from rag.assistant.contracts import LOCAL_PROJECT, Cancellation, ExecutionContext, ProjectScope
from rag.assistant.policy import PolicyService, grants
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool, database_tools


def tools_for(policy, connected):
    project = ProjectScope(LOCAL_PROJECT, documents=True, connection_id=str(uuid.uuid4()) if connected else None)
    context = ExecutionContext(
        project=project,
        principal_id=str(uuid.uuid4()),
        principal_kind="local-owner",
        session_ref="eval",
        permissions=grants("local-owner", project),
        correlation_id=str(uuid.uuid4()),
        deadline=time.monotonic() + 24 * 3600,
    )
    return policy.visible(context)


def judge(raw, visible, expect):
    """(what was decided, correct, argument problem or None, plan or None) for one answer of the model."""
    try:
        plan = planner.parse(raw)
    except planner.PlanError:
        return "planning_failed", False, None, None
    if plan.decision != "tool":
        return plan.decision, plan.decision in expect, None, plan
    offered = {tool.definition.id: tool for tool in visible}
    if plan.tool not in offered:
        return f"not_offered:{plan.tool}", False, None, plan
    problem = None
    try:
        offered[plan.tool].definition.input_model.model_validate(plan.arguments, strict=True)
    except ValueError:
        problem = "invalid_arguments"
    return plan.tool, plan.tool in expect and problem is None, problem, plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("cases", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--no-schema", action="store_true")
    options = parser.parse_args(argv)
    cases = [json.loads(line) for line in options.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    registry = ToolRegistry([DocumentSearchTool(lambda query: [], 10), *database_tools(None, 10)])
    policy = PolicyService(registry)
    mode = "json only" if options.no_schema else "schema-constrained"
    print(f"model={config.ASSISTANT_PLANNER_MODEL} cases={len(cases)} file={options.cases} format={mode}", flush=True)
    rows = []
    for case in cases:
        visible = tools_for(policy, case["connection"])
        response_format = "json" if options.no_schema else planner.output_schema(visible)
        started = time.monotonic()
        raw = assistant_wiring.local_model(
            planner.messages(visible, case["message"]), Cancellation(), response_format=response_format
        )
        decided, correct, problem, plan = judge(raw, visible, case["expect"])
        rows.append(
            {
                **case,
                "decided": decided,
                "correct": correct,
                "argument_problem": problem,
                "arguments": plan.arguments if plan else None,
                "question": plan.question if plan else None,
                "raw": raw,
                "seconds": round(time.monotonic() - started, 1),
            }
        )
        mark = "ok  " if correct else "MISS"
        extra = f"  args={rows[-1]['arguments']}" if problem else ""
        if decided == "clarify":
            extra = f"  question={plan.question!r}"
        print(f"{mark} {case['id']:8} expect={'|'.join(case['expect']):38} got={decided}{extra}", flush=True)

    by_category = collections.defaultdict(list)
    for row in rows:
        by_category[row["category"]].append(row)
    print("\ncategory            correct")
    for category, items in by_category.items():
        print(f"{category:18}  {sum(r['correct'] for r in items):2}/{len(items)}")
    registered = {tool.definition.id for tool in registry.all()}
    calls = [r for r in rows if r["arguments"] is not None and r["decided"] in registered]
    bad = [r for r in rows if r["argument_problem"]]
    foreign = [r for r in rows if r["decided"].startswith("not_offered:")]
    print(f"{'all':18}  {sum(r['correct'] for r in rows):2}/{len(rows)}")
    print(f"tool calls: {len(calls)}; with arguments that break the contract: {len(bad)}")
    print(
        f"named a tool that was not offered: {len(foreign)}; unreadable answers: "
        f"{sum(r['decided'] == 'planning_failed' for r in rows)}"
    )
    print(f"seconds per case: mean {sum(r['seconds'] for r in rows) / len(rows):.1f}")
    if options.report:
        options.report.parent.mkdir(parents=True, exist_ok=True)
        options.report.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"report: {options.report}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
