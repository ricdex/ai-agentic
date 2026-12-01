import json
from types import SimpleNamespace

import pytest
import selection_layer as sl

LABELS = sl.TASK_TYPES


# --- reglas ------------------------------------------------------------------

def test_keyword_selector_picks_best_label_with_confidence():
    sel = sl.KeywordSelector({"a": ["foo", "bar"], "b": ["baz"]})
    choice = sel.classify("foo bar baz", ["a", "b"])
    assert choice.label == "a" and choice.confidence == pytest.approx(2 / 3)
    assert choice.scores == {"a": 2.0, "b": 1.0}


def test_keyword_selector_abstains_without_match():
    choice = sl.KeywordSelector({"a": ["foo"]}).classify("nada que ver", ["a"])
    assert choice.label is None and choice.confidence == 0.0


# --- modelo chico con enum ---------------------------------------------------

class FakeClient:
    def __init__(self, payload):
        self.calls, self.payload = [], payload
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(self.payload))])


def test_claude_selector_sends_enum_schema_and_parses():
    client = FakeClient({"label": "codigo", "confidence": 1.7})
    choice = sl.ClaudeSelector(client, model="m").classify("hay un bug", LABELS)
    assert choice.label == "codigo" and choice.confidence == 1.0   # clamp
    schema = client.calls[0]["output_config"]["format"]["schema"]
    assert schema["properties"]["label"]["enum"] == list(LABELS)
    assert client.calls[0]["model"] == "m"


def test_claude_selector_rejects_label_outside_enum():
    choice = sl.ClaudeSelector(FakeClient({"label": "poesia", "confidence": 0.9})).classify("x", LABELS)
    assert choice.label is None


# --- cascada -----------------------------------------------------------------

class Fixed:
    def __init__(self, name, label, conf):
        self.name, self.label, self.conf, self.called = name, label, conf, 0

    def classify(self, text, labels):
        self.called += 1
        return sl.Choice(self.label, self.conf, self.name)


def test_cascade_stops_at_first_confident_selector():
    cheap, expensive = Fixed("cheap", "faq", 0.9), Fixed("exp", "codigo", 0.9)
    assert sl.Cascade([cheap, expensive]).classify("x", LABELS).selector == "cheap"
    assert expensive.called == 0


def test_cascade_escalates_and_falls_back():
    cheap, expensive = Fixed("cheap", "faq", 0.3), Fixed("exp", "codigo", 0.8)
    assert sl.Cascade([cheap, expensive]).classify("x", LABELS).label == "codigo"
    unsure = sl.Cascade([Fixed("a", None, 0), Fixed("b", "faq", 0.2)], fallback="analisis")
    choice = unsure.classify("x", LABELS)
    assert (choice.label, choice.selector) == ("analisis", "fallback")


# --- ranking bajo presupuesto -------------------------------------------------

def test_select_within_budget_filters_ranks_and_respects_budget():
    cands = [
        sl.Candidate("a", "rollback de producción con el pipeline"),
        sl.Candidate("b", "rollback de producción manual " + "x" * 400),
        sl.Candidate("c", "reunión de planificación"),
    ]
    sel = sl.select_within_budget("rollback producción", cands, budget_tokens=30)
    assert [c.id for c, _ in sel.chosen] == ["a"]
    assert (sel.dropped_low_score, sel.dropped_budget) == (1, 1)
    assert sel.tokens_used == sl.tokens(cands[0].text) < sel.tokens_all


def test_select_within_budget_k_and_custom_score():
    cands = [sl.Candidate(str(i), f"doc {i}") for i in range(5)]
    sel = sl.select_within_budget("q", cands, budget_tokens=1000, min_score=0,
                                  k=2, score=lambda q, t: int(t[-1]) / 10)
    assert [c.id for c, _ in sel.chosen] == ["4", "3"] and sel.dropped_budget == 3


def test_lexical_score_empty_query():
    assert sl.lexical_score("a b", "texto") == 0.0


# --- routing -----------------------------------------------------------------

@pytest.fixture
def router():
    return sl.ModelRouter(sl.KeywordSelector(sl.TASK_KEYWORDS))


@pytest.mark.parametrize("task, tier", [
    ("¿Cuál es el horario de soporte?", None),
    ("¿Cuál es el precio del plan Pro?", "fast"),
    ("Extraé los campos de esta factura", "fast"),
    ("Hay un bug en la función de descuentos", "balanced"),
    ("Hay un bug en el endpoint de pagos", "frontier"),
    ("Compará dos estrategias", "frontier"),
    ("algo sin ninguna pista", "frontier"),
])
def test_router_tiers(router, task, tier):
    route = router.route(task)
    assert route.tier == tier
    assert route.model == (sl.MODEL_TIERS[tier]["model"] if tier else None)


def test_router_never_short_circuits_risky_faq(router):
    route = router.route("horario para borrar datos de producción")
    assert route.tier == "frontier"


def test_router_long_code_goes_to_frontier(router):
    assert router.route("bug " + "x" * 9000).tier == "frontier"


# --- evaluación --------------------------------------------------------------

def test_evaluate_selector_counts_hits_abstentions_and_confusion():
    sel = sl.KeywordSelector({"faq": ["horario"], "codigo": ["bug"]})
    report = sl.evaluate_selector(
        sel, [("horario", "faq"), ("bug", "codigo"), ("nada", "faq"), ("bug", "faq")], ["faq", "codigo"])
    assert report.accuracy == 0.5 and report.abstained == 1
    assert report.confusion == {("faq", None): 1, ("faq", "codigo"): 1}
    assert "accuracy=50%" in report.line()


def test_main_runs_offline(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    sl.main()
    out = capsys.readouterr().out
    assert "sin LLM" in out and "tokens inyectados" in out


def test_main_with_key_uses_cascade(monkeypatch, capsys):
    import sys
    client = FakeClient({"label": "faq", "confidence": 0.9})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda: client))
    sl.main()
    assert "cascada" in capsys.readouterr().out and client.calls
