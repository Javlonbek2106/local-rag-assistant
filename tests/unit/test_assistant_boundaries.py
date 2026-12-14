"""M4.5: the boundaries of the orchestrator, as tests."""

import ast

from rag import config
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool, database_tools
from rag.auth import events
from tests.unit.test_connector_boundaries import calls_of, imports, starts

CORE = config.ROOT / "rag" / "assistant"
RAG = config.ROOT / "rag"


def test_the_core_knows_no_connector_model_database_authentication_or_document_code():
    allowed = ("rag.assistant", "rag.config")
    for path in CORE.glob("*.py"):
        bad = [
            n for n in imports(path) if (n == "rag" or n.startswith("rag.")) and not starts(n, allowed) and n != "rag"
        ]
        assert not bad, f"{path.name} imports {bad}"
        outside = [
            n for n in imports(path) if starts(n, ("psycopg", "pytds", "qdrant_client", "http", "urllib", "socket"))
        ]
        assert not outside, f"{path.name} imports {outside}"


def test_no_part_of_the_orchestrator_can_load_or_evaluate_code_by_name():
    for path in [*CORE.glob("*.py"), RAG / "assistant_tools.py", RAG / "assistant_wiring.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert not names & {"eval", "exec", "compile", "__import__"}, path.name
        assert not [n for n in imports(path) if starts(n, ("importlib", "subprocess", "pickle", "os"))], path.name


def test_the_tools_reach_the_database_only_through_the_service():
    """No driver, no SQL, no parser: only the service's own operations, and execution only through execute_sql."""
    source = (RAG / "assistant_tools.py").read_text(encoding="utf-8")
    assert not [
        n
        for n in imports(RAG / "assistant_tools.py")
        if starts(
            n,
            (
                "rag.db",
                "rag.connector.repository",
                "rag.connector.sqlcheck",
                "rag.connector.snapshots",
                "sqlglot",
                "psycopg",
                "pytds",
            ),
        )
    ]
    assert "load_driver" not in source and "import driver" not in source and "_driver" not in source
    operations = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr == "_service":
            operations.add(node.attr)
    assert operations == {"context", "generate_sql", "validate_sql", "execute_sql"}
    assert calls_of(RAG / "assistant_tools.py", "execute_sql") == {"run"}
    assert source.count("execute_sql(") == 1


def test_only_the_tools_and_the_wiring_connect_the_core_to_the_application():
    allowed = {"api.py", "assistant_wiring.py", "assistant_tools.py"}
    for path in RAG.glob("*.py"):
        if path.name not in allowed:
            assert not [
                n for n in imports(path) if starts(n, ("rag.assistant", "rag.assistant_wiring", "rag.assistant_tools"))
            ], path.name
    for path in (RAG / "connector").rglob("*.py"):
        assert not [
            n for n in imports(path) if starts(n, ("rag.assistant", "rag.assistant_tools", "rag.assistant_wiring"))
        ], path.name


def test_every_tool_of_the_application_is_registered_acceptably_and_known_to_the_security_log():
    registry = ToolRegistry([DocumentSearchTool(lambda q: [], 10), *database_tools(None, 10)])
    assert {t.definition.id for t in registry.all()} == events.TOOL_IDS


INPUT_CONTRACTS = {
    "documents.search": ("DocumentSearchArguments", {"query"}),
    "database.schema": ("DatabaseSchemaArguments", set()),
    "database.propose_query": ("DatabaseProposeArguments", set()),
    "database.execute_query": ("DatabaseExecuteArguments", {"sql"}),
}


def test_every_tool_has_its_own_closed_input_contract():
    tools = [DocumentSearchTool(lambda q: [], 10), *database_tools(None, 10)]
    found = {}
    for tool in tools:
        model = tool.definition.input_model
        schema = model.model_json_schema()
        assert schema["additionalProperties"] is False, tool.definition.id
        assert set(schema.get("required", [])) == set(schema.get("properties", {})), tool.definition.id
        found[tool.definition.id] = (model.__name__, set(schema.get("properties", {})))
    assert found == INPUT_CONTRACTS
    assert len({tool.definition.input_model for tool in tools}) == len(tools)  # no contract is shared


def test_nothing_in_the_orchestrator_repairs_or_drops_what_the_model_sent():
    source = (CORE / "orchestrator.py").read_text(encoding="utf-8")
    assert "arguments = {}" not in source and "RESERVED_ARGUMENTS" not in source
    assert "arguments.pop" not in source and "del arguments" not in source


def test_only_the_execution_tool_returns_rows_and_it_alone_needs_approval_and_is_hidden_from_the_planner():
    tools = [DocumentSearchTool(lambda q: [], 10), *database_tools(None, 10)]
    for tool in tools:
        execution = tool.definition.id == "database.execute_query"
        assert (tool.definition.requires_approval, not tool.definition.planner_visible, tool.returns_data) == (
            execution,
            execution,
            execution,
        )
        assert tool.definition.classification == "read_only"
