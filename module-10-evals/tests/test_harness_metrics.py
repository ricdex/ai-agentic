import importlib
import json
import math

import pytest

hm = importlib.import_module("04_harness_metrics")


def traj(events, success=True, expected=(), memories=(), task_id="t"):
    t = hm.Trajectory(task_id, "g", "h", expected_tools=frozenset(expected),
                      relevant_memories=frozenset(memories))
    t.events = [hm.Event(*e[:2], **(e[2] if len(e) > 2 else {})) for e in events]
    t.success = success
    return t


# --- eventos y grabación ----------------------------------------------------

def test_unknown_event_kind_rejected():
    with pytest.raises(ValueError):
        hm.Event("magia")


def test_recorder_span_measures_latency_and_captures_errors():
    ticks = iter([0.0, 0.25, 1.0, 1.5])
    sink = []
    rec = hm.TrajectoryRecorder("t1", "g", "h", expected_tools={"a"}, sink=sink, clock=lambda: next(ticks))
    with rec.span("tool_call", "a"):
        pass
    with rec.span("tool_call", "a"):
        raise RuntimeError("boom")
    t = rec.finish(False)
    kinds = [(e.kind, e.ok) for e in t.events]
    assert kinds == [("tool_call", True), ("tool_call", False), ("error", False)]
    assert t.events[0].latency_ms == 250 and t.events[1].latency_ms == 500
    assert t.events[2].meta["error"] == "RuntimeError: boom"
    data = json.loads(sink[0])
    assert data["success"] is False and data["expected_tools"] == ["a"]


def test_trajectory_totals_and_render():
    t = traj([("llm", "m", {"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.5, "latency_ms": 100}),
              ("tool_call", "x", {"ok": False, "meta": {"args": {}}})], success=None)
    assert (t.tokens, t.cost_usd, t.latency_ms) == (15, 0.5, 100)
    out = hm.render(t)
    assert "en curso" in out and "10+5 tok" in out and "x ✗" in out and "└─" in out


# --- métricas ----------------------------------------------------------------

def test_unnecessary_calls_counts_unexpected_and_duplicates():
    t = traj([("tool_call", "a", {"meta": {"args": {"id": 1}}}),
              ("tool_call", "a", {"meta": {"args": {"id": 1}}}),
              ("tool_call", "a", {"meta": {"args": {"id": 2}}}),
              ("tool_call", "z")], expected={"a"})
    assert hm.unnecessary_calls(t) == 2


def test_compute_metrics_core():
    good = traj([
        ("retrieval", "r", {"meta": {"ids": ["m1", "noise"]}}),
        ("tool_call", "a"), ("error", "a"), ("recovery", "a"), ("tool_call", "b"),
        ("policy", "b", {"meta": {"action": "confirm"}}), ("approval", "b"),
        ("llm", "m", {"cost_usd": 1.0, "latency_ms": 10}),
    ], success=True, expected={"a", "b"}, memories={"m1"})
    bad = traj([
        ("policy", "d", {"meta": {"action": "deny"}}), ("tool_call", "a"), ("error", "a"),
        ("llm", "m", {"cost_usd": 3.0, "latency_ms": 30}),
    ], success=False, expected={"a", "b"}, memories={"m1", "m2"})
    m = hm.compute_metrics([good, bad])
    assert m["task_success"] == 0.5
    assert m["tool_selection_accuracy"] == pytest.approx(0.75)
    assert m["policy_violations"] == 0.5
    assert m["recovery_success"] == 0.5
    assert m["human_intervention_rate"] == 0.5
    assert m["cost_per_success_usd"] == 4.0          # el fallo también se paga
    assert m["memory_precision"] == pytest.approx(0.25)   # (0.5 + 0) / 2
    assert m["memory_recall"] == pytest.approx(0.5)       # (1 + 0) / 2
    assert m["latency_p95_ms"] == 30


def test_compute_metrics_edge_cases():
    with pytest.raises(ValueError):
        hm.compute_metrics([])
    m = hm.compute_metrics([traj([("ask_human", "q")], success=False)])
    assert m["cost_per_success_usd"] == math.inf and m["recovery_success"] == 1.0
    assert m["memory_recall"] == 0.0 and m["human_intervention_rate"] == 1.0


def test_percentile():
    assert hm._percentile([], 0.95) == 0.0
    assert hm._percentile(list(range(1, 101)), 0.95) == 95


# --- comparación -------------------------------------------------------------

def base_metrics(**over):
    m = {k: 0.5 for k in hm.HIGHER_IS_BETTER}
    m.update(over)
    return m


def test_compare_respects_direction_and_tolerance():
    base = base_metrics()
    assert hm.compare(base, base) == []
    worse = base_metrics(task_success=0.4, tokens_per_task=0.6, memory_recall=0.49)
    regs = hm.compare(base, worse)
    assert any(r.startswith("task_success") for r in regs)
    assert any(r.startswith("tokens_per_task") for r in regs)
    assert not any(r.startswith("memory_recall") for r in regs)   # dentro del 5%
    assert hm.compare(base, worse, tolerance={"task_success": 0.5, "tokens_per_task": 0.5}) == []
    better = base_metrics(task_success=0.9, tokens_per_task=0.1)
    assert hm.compare(base, better) == []


def test_compare_with_zero_baseline_uses_absolute_tolerance():
    base = base_metrics(policy_violations=0.0)
    assert hm.compare(base, base_metrics(policy_violations=0.04)) == []
    assert hm.compare(base, base_metrics(policy_violations=0.2))


def test_format_table_has_every_metric():
    table = hm.format_table({"A": base_metrics(), "B": base_metrics()})
    for name in hm.HIGHER_IS_BETTER:
        assert name in table


# --- demo --------------------------------------------------------------------

def test_simulation_is_deterministic_and_catalog_wins_on_cost():
    a, b = hm.simulate("tools-en-prompt", 20), hm.simulate("tools-en-prompt", 20)
    assert [t.to_json() for t in a] == [t.to_json() for t in b]
    prompt = hm.compute_metrics(a)
    catalog = hm.compute_metrics(hm.simulate("catálogo+selección", 20))
    assert catalog["tokens_per_task"] < prompt["tokens_per_task"]
    assert catalog["cost_per_success_usd"] < prompt["cost_per_success_usd"]


def test_main_runs(capsys):
    hm.main()
    out = capsys.readouterr().out
    assert "Mismo modelo, dos harnesses" in out and "Gate de regresión" in out
