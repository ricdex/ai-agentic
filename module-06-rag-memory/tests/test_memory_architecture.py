import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

mem = importlib.import_module("07_memory_architecture")
Scope = mem.Scope

NOW = datetime(2026, 11, 30, tzinfo=UTC)
LEAD = mem.Context("lucia", "acme", project="pay", roles=frozenset({"maintainer"}))
ANA = mem.Context("ana", "acme", project="pay")
BOB = mem.Context("bob", "acme")
OTHER_WS = mem.Context("eve", "globex", roles=frozenset({"maintainer"}))


def cand(fact, subject="t.x", scope=Scope.USER, conf=0.9, kind="preference"):
    return mem.Candidate(fact, subject, kind, scope, conf)


@pytest.fixture
def store():
    return mem.MemoryStore()


@pytest.fixture
def consolidator(store):
    return mem.Consolidator(store)


# --- contexto y alcance -----------------------------------------------------

def test_context_owners():
    ctx = mem.Context("ana", "acme", project="pay", skills=("aws",))
    assert ctx.readable_owners() == {"user:ana", "workspace:acme", "project:pay", "skill:aws"}
    assert BOB.owner(Scope.PROJECT) is None and BOB.owner(Scope.SKILL) is None
    assert ctx.owner(Scope.SKILL, "aws") == "skill:aws"


@pytest.mark.parametrize("requested, ctx, expected", [
    (Scope.WORKSPACE, LEAD, (Scope.WORKSPACE, False)),
    (Scope.WORKSPACE, ANA, (Scope.USER, True)),           # sin rol: queda en user + promoción
    (Scope.PROJECT, ANA, (Scope.PROJECT, False)),
    (Scope.PROJECT, BOB, (Scope.USER, False)),            # sin proyecto activo
    (Scope.SKILL, BOB, (Scope.USER, False)),
    (Scope.SKILL, mem.Context("x", "acme", skills=("aws",)), (Scope.SKILL, False)),
    (Scope.USER, BOB, (Scope.USER, False)),
])
def test_resolve_scope_caps_by_role_and_context(requested, ctx, expected):
    assert mem.resolve_scope(requested, ctx) == expected


# --- consolidación ----------------------------------------------------------

def test_normalize_fact():
    assert mem.normalize_fact("  usamos   mermaid. ") == "Usamos mermaid"
    assert mem.normalize_fact("") == ""


def test_low_confidence_and_empty_are_discarded(consolidator, store):
    r = consolidator.consolidate([cand("Hace calor", conf=0.2), cand("  ")], ANA, "c:1", NOW)
    assert r.discarded == ["Hace calor", "  "] and store.all() == []


def test_record_has_scope_owner_provenance_and_ttl(consolidator, store):
    consolidator.consolidate([cand("Stripe 2026-09", "pay.stripe", Scope.PROJECT)], ANA, "conv:9#t3", NOW)
    (rec,) = store.all()
    assert (rec.scope, rec.owner, rec.source, rec.author) == (Scope.PROJECT, "project:pay", "conv:9#t3", "ana")
    assert rec.expires_at == NOW + timedelta(days=90)
    assert rec.is_live(NOW) and not rec.is_live(NOW + timedelta(days=91))


def test_same_subject_new_value_supersedes(consolidator, store):
    consolidator.consolidate([cand("Diagramas en PlantUML", "diagrams.tool", Scope.WORKSPACE)], LEAD, "c:1", NOW)
    r = consolidator.consolidate(
        [cand("Diagramas en Mermaid, no en PlantUML", "diagrams.tool", Scope.WORKSPACE)], LEAD, "c:2", NOW)
    assert r.superseded == ["Diagramas en PlantUML"]
    old, new = sorted(store.all(), key=lambda x: x.source)
    assert old.status == "superseded" and old.superseded_by == new.id
    assert new.supersedes == old.id and new.is_live(NOW)


def test_same_subject_same_fact_is_duplicate(consolidator, store):
    c = cand("Diagramas en Mermaid", "diagrams.tool", Scope.WORKSPACE)
    consolidator.consolidate([c], LEAD, "c:1", NOW)
    r = consolidator.consolidate([c], LEAD, "c:2", NOW)
    assert r.duplicates == ["Diagramas en Mermaid"] and len(store.all()) == 1


def test_similar_fact_with_different_subject_is_duplicate(consolidator, store):
    consolidator.consolidate([cand("Los deploys usan prod-servicio-fecha", "deploy.naming")], ANA, "c:1", NOW)
    r = consolidator.consolidate([cand("Los deploys usan prod-servicio-fecha", "deploy.name")], ANA, "c:2", NOW)
    assert r.duplicates and len(store.all()) == 1


def test_same_fact_in_different_owner_is_not_duplicate(consolidator, store):
    consolidator.consolidate([cand("Respuestas cortas")], ANA, "c:1", NOW)
    r = consolidator.consolidate([cand("Respuestas cortas")], BOB, "c:2", NOW)
    assert r.added == ["Respuestas cortas"] and len(store.all()) == 2


def test_workspace_candidate_from_non_maintainer_requests_promotion(consolidator, store):
    r = consolidator.consolidate([cand("Indentamos con tabs", "style.indent", Scope.WORKSPACE)], ANA, "c:1", NOW)
    (rec,) = store.all()
    assert rec.scope is Scope.USER and r.promotion_requests == [rec.id]


# --- promoción --------------------------------------------------------------

def test_promote_requires_role_and_keeps_provenance(consolidator, store):
    consolidator.consolidate([cand("Indentamos con tabs", "style.indent", Scope.WORKSPACE)], ANA, "c:1", NOW)
    (rec,) = store.all()
    with pytest.raises(PermissionError):
        mem.promote(store, rec.id, BOB, NOW)
    promoted = mem.promote(store, rec.id, LEAD, NOW)
    assert promoted.owner == "workspace:acme" and promoted.id != rec.id
    assert f"promoted:{rec.id} by lucia" in promoted.source and "c:1" in promoted.source
    assert store.get(rec.id).status == "superseded"


# --- búsqueda y alcance -----------------------------------------------------

def seed(store, consolidator):
    consolidator.consolidate([cand("Diagramas de arquitectura en Mermaid", "diagrams.tool", Scope.WORKSPACE)],
                             LEAD, "c:1", NOW)
    consolidator.consolidate([cand("Prefiero respuestas cortas", "responses.style")], ANA, "c:2", NOW)
    consolidator.consolidate([cand("Stripe version 2026-09", "pay.stripe", Scope.PROJECT)], ANA, "c:3", NOW)


def test_user_memory_is_private(store, consolidator):
    seed(store, consolidator)
    assert [r.fact for r, _ in store.search("respuestas cortas", ANA, NOW)] == ["Prefiero respuestas cortas"]
    assert store.search("respuestas cortas", BOB, NOW) == []


def test_workspace_memory_is_shared_but_not_across_workspaces(store, consolidator):
    seed(store, consolidator)
    assert store.search("diagrama de arquitectura", BOB, NOW)
    assert store.search("diagrama de arquitectura", OTHER_WS, NOW) == []


def test_project_memory_expires(store, consolidator):
    seed(store, consolidator)
    assert store.search("stripe version", ANA, NOW)
    assert store.search("stripe version", ANA, NOW + timedelta(days=120)) == []


def test_superseded_memory_is_not_retrieved(store, consolidator):
    consolidator.consolidate([cand("Diagramas en PlantUML", "d.tool", Scope.WORKSPACE)], LEAD, "c:1", NOW)
    consolidator.consolidate([cand("Diagramas en Mermaid", "d.tool", Scope.WORKSPACE)], LEAD, "c:2", NOW)
    assert [r.fact for r, _ in store.search("diagramas", BOB, NOW)] == ["Diagramas en Mermaid"]


def test_search_ranks_and_limits(store, consolidator):
    seed(store, consolidator)
    hits = store.search("diagrama arquitectura respuestas", ANA, NOW, k=1)
    assert len(hits) == 1 and hits[0][1] > 0


def test_lexical_helpers_handle_empty_and_plurals():
    assert mem._lexical_similarity("", "") == 0.0
    assert mem._query_coverage("de la", "algo") == 0.0
    assert mem._query_coverage("diagrama", "los diagramas") == 1.0


def test_embedder_is_used_when_provided():
    store = mem.MemoryStore(embedder=lambda t: [1.0, 0.0] if "mermaid" in t.lower() else [0.0, 1.0])
    assert store.similarity("Mermaid", "mermaid!") == pytest.approx(1.0)
    assert store.relevance("Mermaid", "otro") == pytest.approx(0.0)


# --- recuperación híbrida ---------------------------------------------------

def test_auto_retrieve_formats_with_provenance(store, consolidator):
    seed(store, consolidator)
    block = mem.auto_retrieve(store, ANA, "diagrama de arquitectura", NOW)
    assert block.startswith("<memory>") and "[workspace]" in block and "fuente: c:1" in block
    assert mem.auto_retrieve(store, ANA, "kubernetes", NOW) == ""


def test_handle_search_memory(store, consolidator):
    seed(store, consolidator)
    out = json.loads(mem.handle_search_memory(store, ANA, {"query": "stripe"}, NOW))
    assert out == [{"fact": "Stripe version 2026-09", "scope": "project", "source": "c:3",
                    "recorded_at": "2026-11-30"}]
    assert "error" in json.loads(mem.handle_search_memory(store, ANA, {"query": " "}, NOW))


# --- cola y hot path --------------------------------------------------------

def test_queue_defers_extraction_until_drain(store, consolidator):
    calls = []

    def extract(text):
        calls.append(text)
        return [cand(text)]

    q = mem.ConsolidationQueue()
    q.enqueue("Hecho uno", ANA, "c:1")
    q.enqueue("Hecho dos", BOB, "c:2")
    assert len(q) == 2 and calls == []          # el hot path no llama al LLM
    report = q.drain(extract, consolidator, NOW)
    assert calls == ["Hecho uno", "Hecho dos"] and len(q) == 0
    assert report.added == ["Hecho uno", "Hecho dos"]


# --- extractor con Claude (cliente falso) ----------------------------------

def test_claude_extractor_parses_structured_output():
    payload = {"facts": [{"fact": "Usamos Mermaid", "subject": "d.tool", "kind": "convention",
                          "scope": "workspace", "confidence": 1.7}]}
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(payload))])

    extract = mem.claude_extractor(SimpleNamespace(messages=SimpleNamespace(create=create)), model="m")
    (c,) = extract("dejamos PlantUML")
    assert (c.fact, c.scope, c.confidence) == ("Usamos Mermaid", Scope.WORKSPACE, 1.0)  # clamp
    assert calls[0]["output_config"]["format"]["schema"] is mem.EXTRACT_SCHEMA


def test_claude_extractor_without_text_block_returns_empty():
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: SimpleNamespace(content=[])))
    assert mem.claude_extractor(client)("hola") == []


# --- demo -------------------------------------------------------------------

def test_demo_extractor_first_match_wins():
    (c,) = mem._demo_extractor("Dejamos PlantUML, ahora Mermaid")
    assert "Mermaid" in c.fact
    assert mem._demo_extractor("nada") == []


def test_main_runs_offline(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    mem.main()
    out = capsys.readouterr().out
    assert "superseded          ['Los diagramas de arquitectura se hacen en PlantUML']" in out
    assert "requiere rol 'maintainer'" in out
