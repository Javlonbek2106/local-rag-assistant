"""The AI orchestrator and its tool registry (roadmap M4.5, docs/ai-orchestrator.md).

This package is the core: contracts, the registry, the policy, approvals, bounded execution, planning, synthesis, the
orchestration pipeline and its two routes. It imports nothing of the connector, the model client, the database, the
authentication layer or the document side (tests/unit/test_assistant_boundaries.py): the tools that reach those live in
rag/assistant_tools.py and are put together in rag/assistant_wiring.py.
"""
