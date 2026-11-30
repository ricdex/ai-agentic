import json
from types import SimpleNamespace

import code_execution as ce
import pytest


@pytest.fixture(scope="module")
def tools():
    return ce.build_demo_tools(n_customers=40)


@pytest.fixture
def sandbox(tools):
    return ce.Sandbox(tools, timeout_s=5)


# --- sandbox: camino feliz --------------------------------------------------

def test_program_calls_tools_and_returns_result(sandbox):
    run = sandbox.run(
        "cs = tools.crm.search_customers(status='active')\n"
        "print('hola')\n"
        "result = {'n': len(cs), 'first': cs[0]['id']}"
    )
    assert run.ok and run.result["n"] > 0 and run.result["first"].startswith("c")
    assert run.stdout == "hola\n"  # print() no rompe el protocolo
    assert run.tool_calls == ["crm.search_customers"]


def test_demo_program_matches_direct_computation(tools, sandbox):
    run = sandbox.run(ce.DEMO_PROGRAM)
    active = tools["crm.search_customers"](status="active")
    expected = 0
    for c in active:
        overdue = [i for i in tools["billing.list_invoices"](customer_id=c["id"]) if i["status"] == "overdue"]
        if overdue and tools["support.open_tickets"](customer_id=c["id"]) >= 2:
            expected += 1
    assert run.ok and run.result["at_risk"] == expected
    assert sum(run.result["by_segment"].values()) == expected


def test_missing_result_is_none_and_non_json_result_is_repr(sandbox):
    assert sandbox.run("x = 1").result is None
    run = sandbox.run("result = {1, 2}")
    assert run.ok and run.result == "{1, 2}"


# --- sandbox: límites -------------------------------------------------------

def test_tool_outside_allowlist_raises_tool_error(sandbox):
    run = sandbox.run("result = tools.payments.refund(customer_id='c1')")
    assert not run.ok and "tool no permitida: payments.refund" in run.error
    assert run.tool_calls == []


def test_code_can_catch_tool_errors(sandbox):
    run = sandbox.run(
        "try:\n    tools.crm.search_customers(status='x')\n"
        "except ToolError as e:\n    result = str(e)"
    )
    assert run.ok and "status inválido" in run.result


def test_max_tool_calls(tools):
    run = ce.Sandbox(tools, max_tool_calls=3).run(
        "for _ in range(10):\n    tools.crm.search_customers(status='active')"
    )
    assert not run.ok and "límite de 3 llamadas" in run.error and len(run.tool_calls) == 3


def test_timeout_kills_infinite_loop(tools):
    run = ce.Sandbox(tools, timeout_s=1).run("while True:\n    pass")
    assert not run.ok and run.error.startswith("timeout") and run.duration_s < 3


def test_environment_does_not_leak_harness_secrets(sandbox, monkeypatch):
    monkeypatch.setenv("BILLING_API_TOKEN", "tok-secreto")
    run = sandbox.run("import os\nresult = os.environ.get('BILLING_API_TOKEN')")
    assert run.ok and run.result is None


def test_runs_in_temporary_workdir(sandbox):
    run = sandbox.run("import os\nresult = os.getcwd()")
    assert run.ok and "agent-sandbox-" in run.result


def test_private_attributes_are_not_proxied(sandbox):
    run = sandbox.run("result = tools._secret")
    assert not run.ok and "AttributeError" in run.error


def test_code_error_reports_last_line(sandbox):
    run = sandbox.run("print('antes')\nresult = 1/0")
    assert not run.ok and run.error == "ZeroDivisionError: division by zero" and run.stdout == "antes\n"


def test_process_exit_without_result(sandbox):
    run = sandbox.run("import os\nos._exit(0)")
    assert not run.ok and "sin resultado" in run.error


# --- lo que vuelve al modelo ------------------------------------------------

def test_for_model_ok_error_and_truncation():
    ok = json.loads(ce.SandboxResult(True, {"a": 1}, stdout="x", tool_calls=["t"]).for_model())
    assert ok == {"ok": True, "tool_calls": 1, "result": {"a": 1}, "stdout": "x"}
    err = json.loads(ce.SandboxResult(False, error="boom").for_model())
    assert err == {"ok": False, "tool_calls": 0, "error": "boom"}
    big = ce.SandboxResult(True, list(range(5000))).for_model(max_chars=100)
    assert len(big) < 200 and "truncado" in big


# --- costo ------------------------------------------------------------------

def test_classic_loop_cost_grows_quadratically():
    small = ce.classic_loop_cost([100] * 10, base_tokens=0)
    large = ce.classic_loop_cost([100] * 100, base_tokens=0)
    assert (small.round_trips, large.round_trips) == (11, 101)
    assert large.input_tokens > 50 * small.input_tokens


def test_code_mode_cost_is_two_round_trips():
    cost = ce.code_mode_cost("x" * 400, {"a": 1}, base_tokens=1000)
    assert cost == ce.LoopCost(2, 1000 + 1000 + 100 + ce.tokens({"a": 1}))


# --- tools de demo ----------------------------------------------------------

def test_demo_tools_are_deterministic():
    a = ce.build_demo_tools(n_customers=5, seed=1)["crm.search_customers"](status="active")
    b = ce.build_demo_tools(n_customers=5, seed=1)["crm.search_customers"](status="active")
    assert a == b


# --- agente con cliente falso -----------------------------------------------

def tool_use(id_, name, input_):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


def resp(stop, *blocks):
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


class FakeClient:
    def __init__(self, responses):
        self.calls, self._it = [], iter(responses)
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        return next(self._it)


def test_run_agent_executes_code_and_returns_answer(sandbox):
    client = FakeClient([
        resp("tool_use", tool_use("t1", "run_code", {"code": "result = 41 + 1"})),
        resp("end_turn", SimpleNamespace(type="text", text="Son 42.")),
    ])
    logs = []
    assert ce.run_agent(client, sandbox, "cuánto", log=logs.append) == "Son 42."
    assert client.calls[0]["tools"] == [ce.RUN_CODE_TOOL]
    tool_result = client.calls[1]["messages"][-2]["content"][0]
    assert json.loads(tool_result["content"])["result"] == 42 and tool_result["is_error"] is False
    assert "0 llamadas" in logs[0]


def test_run_agent_reports_errors_and_unknown_tools(sandbox):
    client = FakeClient([
        resp("tool_use", tool_use("a", "run_code", {"code": "1/0"}), tool_use("b", "rm_rf", {})),
        resp("tool_use", tool_use("c", "run_code", {"code": "result = 1"})),
    ])
    out = ce.run_agent(client, sandbox, "x", max_turns=2, log=lambda _: None)
    assert out.startswith("[detenido")
    first = client.calls[1]["messages"][2]["content"]
    assert [r["is_error"] for r in first] == [True, True] and "desconocida" in first[1]["content"]


def test_main_runs_offline(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    ce.main()
    out = capsys.readouterr().out
    assert "loop clásico" in out and "leer el token del harness    → None" in out
