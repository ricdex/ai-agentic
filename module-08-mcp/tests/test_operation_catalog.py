import importlib
import json
from types import SimpleNamespace

import pytest

oc = importlib.import_module("03_operation_catalog")


@pytest.fixture
def catalog():
    return oc.build_demo_catalog()


# --- registro ---------------------------------------------------------------

def test_register_rejects_unknown_capability_and_duplicates(catalog):
    with pytest.raises(oc.CatalogError, match="capability desconocida"):
        catalog.register(oc.Tool("x.op", "nope", "d", {}, lambda a: None))
    with pytest.raises(oc.CatalogError, match="duplicada"):
        catalog.register(oc.Tool("aws.list_services", "aws", "d", {}, lambda a: None))


def test_skill_must_reference_existing_tools(catalog):
    with pytest.raises(oc.CatalogError, match="inexistentes"):
        catalog.register(oc.Skill("skill.x", "aws", "d", "i", ("aws.no_existe",)))
    # una skill no puede referenciar otra skill
    with pytest.raises(oc.CatalogError, match="inexistentes"):
        catalog.register(oc.Skill("skill.y", "aws", "d", "i", ("skill.overdue_invoices_report",)))


def test_list_capabilities_counts_operations(catalog):
    caps = {c["name"]: c["operations"] for c in catalog.list_capabilities()}
    assert caps == {"aws": 3, "billing": 2, "crm": 1, "jira": 1, "linear": 1}


def test_filler_scales_catalog():
    assert len(oc.build_demo_catalog(filler_per_capability=10)) == 8 + 50


# --- búsqueda ---------------------------------------------------------------

def test_tokenize_splits_snake_case_and_dots():
    assert oc.tokenize("billing.list_invoices") == ["billing", "list", "invoices"]


def test_search_ranks_composite_first_for_team_costs(catalog):
    hits = catalog.search_operations("costo cloud mensual por equipo")
    assert hits[0]["id"] == "aws.monthly_cloud_cost_by_team"
    assert hits[0]["kind"] == "composite"
    assert "input_schema" not in hits[0]  # solo metadata compacta


def test_search_exposes_ambiguity_between_capabilities(catalog):
    hits = catalog.search_operations("crear tarea de seguimiento")
    assert {h["capability"] for h in hits[:2]} == {"jira", "linear"}


def test_search_filters_by_capability_and_limits_k(catalog):
    hits = catalog.search_operations("tarea", capability="linear")
    assert [h["id"] for h in hits] == ["linear.create_issue"]
    assert len(oc.build_demo_catalog(5).search_operations("operación", k=3)) == 3


def test_search_no_match(catalog):
    assert catalog.search_operations("kubernetes") == []
    assert catalog.search_operations("tarea", capability="inexistente") == []


# --- carga y ejecución ------------------------------------------------------

def test_load_tool_returns_schema(catalog):
    loaded = catalog.load_operation("billing.list_invoices")
    assert loaded["kind"] == "tool"
    assert loaded["input_schema"]["required"] == ["customer_id"]


def test_load_skill_resolves_referenced_schemas(catalog):
    loaded = catalog.load_operation("skill.overdue_invoices_report")
    assert loaded["kind"] == "skill"
    assert "overdue" in loaded["instructions"]
    assert [t["id"] for t in loaded["tools"]] == ["crm.search_customers", "billing.list_invoices"]
    # al cargar la skill, sus tools quedan habilitadas para ejecutar
    assert catalog.execute_operation("crm.search_customers", {"status": "active"})["ok"]


def test_execute_requires_load_first(catalog):
    with pytest.raises(oc.CatalogError, match="load_operation"):
        catalog.execute_operation("aws.list_services", {})
    catalog.load_operation("aws.list_services")
    assert catalog.execute_operation("aws.list_services", {})["result"] == ["lambda", "rds", "s3"]


def test_execute_skill_is_rejected(catalog):
    catalog.load_operation("skill.overdue_invoices_report")
    with pytest.raises(oc.CatalogError, match="es una skill"):
        catalog.execute_operation("skill.overdue_invoices_report", {})


def test_unknown_operation(catalog):
    with pytest.raises(oc.CatalogError, match="desconocida"):
        catalog.load_operation("nope")


def test_composite_aggregates_by_team(catalog):
    catalog.load_operation("aws.monthly_cloud_cost_by_team")
    out = catalog.execute_operation("aws.monthly_cloud_cost_by_team", {"month": "2026-11"})
    assert out["result"] == {"payments": 532.5, "platform": 1068.0}


# --- validación de argumentos ----------------------------------------------

SCHEMA = {
    "type": "object",
    "properties": {
        "n": {"type": "integer"},
        "status": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["n"],
}


@pytest.mark.parametrize(
    "args, msg",
    [
        ({}, "requeridos"),
        ({"n": 1, "x": 2}, "desconocidos"),
        ({"n": "1"}, "integer"),
        ({"n": True}, "integer"),  # bool no es integer
        ({"n": 1, "status": "c"}, "uno de"),
        ([], "objeto"),
    ],
)
def test_validate_args_rejects(args, msg):
    with pytest.raises(oc.CatalogError, match=msg):
        oc.validate_args(SCHEMA, args)


def test_validate_args_accepts_valid():
    oc.validate_args(SCHEMA, {"n": 3, "status": "a"})


# --- dispatch ---------------------------------------------------------------

def test_dispatch_routes_all_meta_tools(catalog):
    content, err = oc.dispatch(catalog, "list_capabilities", {})
    assert not err and len(json.loads(content)) == 5
    content, err = oc.dispatch(catalog, "search_operations", {"query": "facturas", "capability": "billing"})
    assert not err and json.loads(content)[0]["id"] == "billing.list_invoices"
    oc.dispatch(catalog, "load_operation", {"id": "jira.create_issue"})
    content, err = oc.dispatch(catalog, "execute_operation", {"id": "jira.create_issue", "args": {"title": "x"}})
    assert not err and json.loads(content)["result"]["key"] == "PLAT-101"


def test_dispatch_returns_errors_instead_of_raising(catalog):
    content, err = oc.dispatch(catalog, "execute_operation", {"id": "jira.create_issue", "args": {}})
    assert err and "load_operation" in json.loads(content)["error"]
    content, err = oc.dispatch(catalog, "borrar_todo", {})
    assert err and "desconocida" in json.loads(content)["error"]


def test_dispatch_catches_handler_failures(catalog):
    def boom(_):
        raise RuntimeError("timeout")

    catalog.register(oc.Tool("aws.flaky", "aws", "d", {"type": "object", "properties": {}}, boom))
    catalog.load_operation("aws.flaky")
    content, err = oc.dispatch(catalog, "execute_operation", {"id": "aws.flaky", "args": {}})
    assert err and json.loads(content)["error"] == "RuntimeError: timeout"


# --- costo de contexto ------------------------------------------------------

def test_meta_tools_are_cheaper_than_full_catalog_at_scale():
    cost = oc.context_cost(oc.build_demo_catalog(filler_per_capability=40))
    assert cost["tools_in_catalog"] == 207
    assert cost["meta_tools_tokens"] * 10 < cost["all_schemas_tokens"]


# --- loop del agente con cliente falso -------------------------------------

def tool_use(id_, name, input_):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


def text(t):
    return SimpleNamespace(type="text", text=t)


class FakeClient:
    def __init__(self, responses):
        self.calls = []
        self._responses = iter(responses)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return next(self._responses)


def resp(stop, *blocks):
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


def test_run_agent_progressive_path(catalog):
    client = FakeClient([
        resp("tool_use", tool_use("t1", "search_operations", {"query": "costo cloud por equipo"})),
        resp("tool_use", tool_use("t2", "load_operation", {"id": "aws.monthly_cloud_cost_by_team"})),
        resp("tool_use", tool_use("t3", "execute_operation",
                                  {"id": "aws.monthly_cloud_cost_by_team", "args": {"month": "2026-11"}})),
        resp("end_turn", text("payments: 532.5, platform: 1068.0")),
    ])
    logs = []
    out = oc.run_agent(client, catalog, "costos", log=logs.append)

    assert out == "payments: 532.5, platform: 1068.0"
    assert client.calls[0]["tools"] is oc.META_TOOLS  # el modelo nunca ve las tools reales
    # `messages` es la misma lista en todas las llamadas: el último tool_result
    # es el penúltimo mensaje (después viene la respuesta final del asistente)
    messages = client.calls[-1]["messages"]
    last_result = messages[-2]["content"][0]
    assert last_result["tool_use_id"] == "t3" and last_result["is_error"] is False
    assert "1068.0" in last_result["content"]
    assert len(logs) == 3


def test_run_agent_batches_parallel_results_and_stops_at_max_turns(catalog):
    loop = resp("tool_use", tool_use("a", "list_capabilities", {}),
                tool_use("b", "execute_operation", {"id": "nope", "args": {}}))
    client = FakeClient([loop, loop])
    out = oc.run_agent(client, catalog, "x", max_turns=2, log=lambda _: None)

    assert out.startswith("[detenido")
    results = client.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]  # un solo mensaje con ambos
    assert results[1]["is_error"] is True


def test_main_without_api_key_runs_offline(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    oc.main()
    out = capsys.readouterr().out
    assert "4 meta-tools" in out and "aws.monthly_cloud_cost_by_team" in out
