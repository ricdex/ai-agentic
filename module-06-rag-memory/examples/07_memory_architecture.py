"""
Módulo 6 — Ejemplo 7: Arquitectura de memoria (alcance, consolidación, ciclo de vida)

El enfoque ingenuo —resumir la conversación, guardar el resumen e inyectarlo
para siempre— funciona en sistemas chicos y no escala. Este ejemplo separa:

  Contexto de trabajo  → lo que está en la ventana ahora (no se guarda acá)
  Memoria durable      → hechos normalizados que valen la pena: el "residuo"
  Recuperación         → híbrida: automática antes del turno + search_memory()

y le da a cada recuerdo:

  Alcance     → user / workspace / project / skill (con dueño)
  Procedencia → de qué conversación salió, quién lo dijo, cuándo
  Ciclo de vida → activo / reemplazado (supersede) / vencido (TTL)

La consolidación (extraer → filtrar → normalizar → deduplicar → reemplazar)
corre FUERA del hot path: el turno solo encola; un worker procesa después.

Regla de alcance: una preferencia de usuario nunca se convierte en política
del workspace en silencio. Escribir en workspace requiere rol; si no, queda
en el alcance del usuario con un pedido de promoción.

Todo es Python puro con dependencias inyectadas (embedder, extractor LLM).

Uso:
    python 07_memory_architecture.py            # demo determinista sin API key
    ANTHROPIC_API_KEY=... python 07_memory_architecture.py   # + extracción con Claude
"""

from __future__ import annotations

import importlib
import json
import os
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

retrieval = importlib.import_module("05_advanced_retrieval")

EXTRACT_MODEL = os.environ.get("MEMORY_EXTRACT_MODEL", "claude-haiku-5-5")

Embedder = Callable[[str], Sequence[float]]


class Scope(Enum):
    USER = "user"            # preferencias personales, forma de trabajar
    WORKSPACE = "workspace"  # convenciones del equipo, decisiones de arquitectura, ownership
    PROJECT = "project"      # objetivos actuales, hallazgos intermedios, preguntas abiertas
    SKILL = "skill"          # procedimientos, episodios, quirks de integraciones


# Cuánto vive cada alcance por defecto. None = hasta que se reemplace.
DEFAULT_TTL: dict[Scope, timedelta | None] = {
    Scope.USER: None,
    Scope.WORKSPACE: None,
    Scope.PROJECT: timedelta(days=90),
    Scope.SKILL: None,
}

WORKSPACE_WRITER_ROLE = "maintainer"


@dataclass(frozen=True)
class Context:
    """Quién pregunta y dónde. Define qué memoria puede leer y escribir."""

    user: str
    workspace: str
    project: str | None = None
    skills: tuple[str, ...] = ()
    roles: frozenset[str] = frozenset()

    def owner(self, scope: Scope, skill: str | None = None) -> str | None:
        if scope is Scope.USER:
            return f"user:{self.user}"
        if scope is Scope.WORKSPACE:
            return f"workspace:{self.workspace}"
        if scope is Scope.PROJECT:
            return f"project:{self.project}" if self.project else None
        return f"skill:{skill}" if skill else None

    def readable_owners(self) -> set[str]:
        owners = {self.owner(Scope.USER), self.owner(Scope.WORKSPACE), self.owner(Scope.PROJECT)}
        owners |= {f"skill:{s}" for s in self.skills}
        return {o for o in owners if o}


@dataclass(frozen=True)
class MemoryRecord:
    id: str
    scope: Scope
    owner: str
    subject: str            # clave estable del tema: "architecture_diagrams.tool"
    kind: str               # preference | convention | decision | finding | quirk
    fact: str               # hecho normalizado, una oración
    source: str             # procedencia: "conv:42#turn3"
    author: str
    recorded_at: datetime
    expires_at: datetime | None = None
    status: str = "active"  # active | superseded
    supersedes: str | None = None
    superseded_by: str | None = None

    def is_live(self, now: datetime) -> bool:
        return self.status == "active" and (self.expires_at is None or now < self.expires_at)


@dataclass(frozen=True)
class Candidate:
    """Lo que propone el extractor. El harness decide si se guarda y dónde."""

    fact: str
    subject: str
    kind: str
    scope: Scope
    confidence: float


@dataclass
class ConsolidationReport:
    added: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)
    discarded: list[str] = field(default_factory=list)
    promotion_requests: list[str] = field(default_factory=list)


def normalize_fact(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text[:1].upper() + text[1:] if text else text


_STOPWORDS = frozenset(
    ["a", "al", "con", "de", "del", "el", "en", "es", "la", "las", "lo", "los", "no", "para", "por", "que", "se", "su", "un", "una", "y", "the", "of", "to"]
)


def _content_tokens(text: str) -> set[str]:
    """Palabras de contenido con un stemming mínimo (plural → singular)."""
    tokens = (t for t in retrieval.tokenize(text) if t not in _STOPWORDS)
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in tokens}


def _lexical_similarity(a: str, b: str) -> float:
    """Jaccard (simétrico): para comparar dos hechos al deduplicar."""
    ta, tb = _content_tokens(a), _content_tokens(b)
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


def _query_coverage(query: str, doc: str) -> float:
    """Qué fracción de la query aparece en el documento: para buscar.
    Fallback sin embeddings; en producción pasá un embedder (Ejemplo 1) o el
    HybridRetriever del Ejemplo 5."""
    q = _content_tokens(query)
    return len(q & _content_tokens(doc)) / len(q) if q else 0.0


# ---------------------------------------------------------------------------
# Store (adaptador). En producción: Postgres/pgvector, DynamoDB + vector index…
# El dominio no cambia: solo esta clase.
# ---------------------------------------------------------------------------

class MemoryStore:
    def __init__(self, embedder: Embedder | None = None) -> None:
        self._records: dict[str, MemoryRecord] = {}
        self._embed = embedder

    def similarity(self, a: str, b: str) -> float:
        if self._embed is None:
            return _lexical_similarity(a, b)
        return retrieval.cosine(self._embed(a), self._embed(b))

    def relevance(self, query: str, doc: str) -> float:
        if self._embed is None:
            return _query_coverage(query, doc)
        return retrieval.cosine(self._embed(query), self._embed(doc))

    def put(self, record: MemoryRecord) -> None:
        self._records[record.id] = record

    def get(self, record_id: str) -> MemoryRecord:
        return self._records[record_id]

    def live(self, owners: set[str], now: datetime) -> list[MemoryRecord]:
        return [r for r in self._records.values() if r.owner in owners and r.is_live(now)]

    def all(self) -> list[MemoryRecord]:
        return list(self._records.values())

    def search(self, query: str, ctx: Context, now: datetime, k: int = 5,
               min_score: float = 0.3) -> list[tuple[MemoryRecord, float]]:
        """Solo devuelve memoria que el contexto puede leer, activa y no vencida.
        El filtro de alcance va ANTES del ranking: nunca se rankea lo que no se puede ver."""
        candidates = self.live(ctx.readable_owners(), now)
        scored = [(r, self.relevance(query, f"{r.subject} {r.fact}")) for r in candidates]
        scored = [(r, s) for r, s in scored if s >= min_score]
        scored.sort(key=lambda rs: (-rs[1], rs[0].id))
        return scored[:k]


# ---------------------------------------------------------------------------
# Consolidación (fuera del hot path)
# ---------------------------------------------------------------------------

def resolve_scope(requested: Scope, ctx: Context) -> tuple[Scope, bool]:
    """Devuelve (alcance final, requiere_promoción).

    El extractor PROPONE un alcance; el harness lo limita según quién habló.
    """
    if requested is Scope.WORKSPACE and WORKSPACE_WRITER_ROLE not in ctx.roles:
        return Scope.USER, True
    if requested is Scope.PROJECT and not ctx.project:
        return Scope.USER, False
    if requested is Scope.SKILL and not ctx.skills:
        return Scope.USER, False
    return requested, False


class Consolidator:
    def __init__(self, store: MemoryStore, min_confidence: float = 0.6,
                 duplicate_threshold: float = 0.8, same_subject_threshold: float = 0.95) -> None:
        """Dos umbrales a propósito: dentro del MISMO tema, "PlantUML" vs "Mermaid" son
        textos muy parecidos pero hechos distintos (reemplazo), así que solo cuenta
        como duplicado algo casi idéntico. Entre temas distintos alcanza con parecido."""
        self.store = store
        self.min_confidence = min_confidence
        self.duplicate_threshold = duplicate_threshold
        self.same_subject_threshold = same_subject_threshold

    def consolidate(self, candidates: Sequence[Candidate], ctx: Context, source: str,
                    now: datetime) -> ConsolidationReport:
        report = ConsolidationReport()
        for cand in candidates:
            if cand.confidence < self.min_confidence or not cand.fact.strip():
                report.discarded.append(cand.fact)
                continue

            scope, needs_promotion = resolve_scope(cand.scope, ctx)
            owner = ctx.owner(scope, ctx.skills[0] if ctx.skills else None)
            fact = normalize_fact(cand.fact)
            live = self.store.live({owner}, now)

            same_subject = [r for r in live if r.subject == cand.subject]
            if same_subject:
                is_dup = any(self.store.similarity(fact, r.fact) >= self.same_subject_threshold
                             for r in same_subject)
            else:
                is_dup = any(self.store.similarity(fact, r.fact) >= self.duplicate_threshold
                             for r in live)
            if is_dup:
                report.duplicates.append(fact)
                continue

            ttl = DEFAULT_TTL[scope]
            record = MemoryRecord(
                id=f"mem_{secrets.token_hex(4)}", scope=scope, owner=owner,
                subject=cand.subject, kind=cand.kind, fact=fact, source=source,
                author=ctx.user, recorded_at=now, expires_at=now + ttl if ttl else None,
                supersedes=same_subject[0].id if same_subject else None,
            )
            for old in same_subject:  # mismo tema, hecho distinto → el nuevo reemplaza
                self.store.put(replace(old, status="superseded", superseded_by=record.id))
                report.superseded.append(old.fact)
            self.store.put(record)
            report.added.append(fact)
            if needs_promotion:
                report.promotion_requests.append(record.id)
        return report


def promote(store: MemoryStore, record_id: str, approver: Context, now: datetime) -> MemoryRecord:
    """Pasar un recuerdo de usuario a workspace es una decisión explícita, con rol."""
    if WORKSPACE_WRITER_ROLE not in approver.roles:
        raise PermissionError(f"promover a workspace requiere rol '{WORKSPACE_WRITER_ROLE}'")
    original = store.get(record_id)
    promoted = replace(
        original, id=f"mem_{secrets.token_hex(4)}", scope=Scope.WORKSPACE,
        owner=approver.owner(Scope.WORKSPACE), recorded_at=now, expires_at=None,
        source=f"promoted:{original.id} by {approver.user} (orig {original.source})",
        supersedes=None, superseded_by=None,
    )
    store.put(promoted)
    # el original de usuario queda reemplazado: una sola fuente de verdad
    store.put(replace(original, status="superseded", superseded_by=promoted.id))
    return promoted


class ConsolidationQueue:
    """El hot path solo encola (O(1), sin LLM). Un worker drena después."""

    def __init__(self) -> None:
        self._items: list[tuple[str, Context, str]] = []

    def enqueue(self, turn_text: str, ctx: Context, source: str) -> None:
        self._items.append((turn_text, ctx, source))

    def __len__(self) -> int:
        return len(self._items)

    def drain(self, extract: Callable[[str], list[Candidate]], consolidator: Consolidator,
              now: datetime) -> ConsolidationReport:
        total = ConsolidationReport()
        items, self._items = self._items, []
        for turn_text, ctx, source in items:
            report = consolidator.consolidate(extract(turn_text), ctx, source, now)
            for name in vars(total):
                getattr(total, name).extend(getattr(report, name))
        return total


# ---------------------------------------------------------------------------
# Extractor con Claude (structured outputs)
# ---------------------------------------------------------------------------

EXTRACT_SYSTEM = """Extraés hechos que valga la pena recordar de un turno de conversación.
Solo hechos durables: preferencias, convenciones del equipo, decisiones, hallazgos del proyecto,
quirks de integraciones. NO guardes saludos, preguntas, ni detalles de la tarea puntual.
Cada hecho: una oración autocontenida y normalizada (sin "el usuario dijo").
subject: clave estable snake_case con punto que identifique el TEMA (no el valor),
p. ej. "architecture_diagrams.tool", "deploy.naming_convention".
scope: user (preferencia personal), workspace (regla del equipo), project (de este proyecto),
skill (cómo usar una integración). Si no hay nada que recordar, devolvé una lista vacía."""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string"},
                    "subject": {"type": "string"},
                    "kind": {"type": "string", "enum": ["preference", "convention", "decision",
                                                        "finding", "quirk"]},
                    "scope": {"type": "string", "enum": [s.value for s in Scope]},
                    "confidence": {"type": "number"},
                },
                "required": ["fact", "subject", "kind", "scope", "confidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}


def claude_extractor(client: Any, model: str = EXTRACT_MODEL) -> Callable[[str], list[Candidate]]:
    def extract(turn_text: str) -> list[Candidate]:
        response = client.messages.create(
            model=model, max_tokens=2048, system=EXTRACT_SYSTEM,
            messages=[{"role": "user", "content": turn_text}],
            output_config={"format": {"type": "json_schema", "schema": EXTRACT_SCHEMA}},
        )
        text = next((b.text for b in response.content if b.type == "text"), '{"facts": []}')
        return [
            Candidate(f["fact"], f["subject"], f["kind"], Scope(f["scope"]),
                      max(0.0, min(1.0, float(f["confidence"]))))
            for f in json.loads(text)["facts"]
        ]

    return extract


# ---------------------------------------------------------------------------
# Recuperación híbrida: automática + bajo demanda
# ---------------------------------------------------------------------------

def format_memories(hits: Sequence[tuple[MemoryRecord, float]]) -> str:
    if not hits:
        return ""
    lines = [f"- [{r.scope.value}] {r.fact} (fuente: {r.source})" for r, _ in hits]
    return "<memory>\n" + "\n".join(lines) + "\n</memory>"


def auto_retrieve(store: MemoryStore, ctx: Context, request: str, now: datetime, k: int = 3) -> str:
    """Antes de la llamada principal: lo probablemente relevante entra al contexto inicial."""
    return format_memories(store.search(request, ctx, now, k=k))


SEARCH_MEMORY_TOOL = {
    "name": "search_memory",
    "description": "Busca en la memoria durable (preferencias, convenciones del equipo, decisiones "
                   "y hallazgos del proyecto) cuando a mitad de la tarea te falta contexto. "
                   "Solo ves memoria de tu usuario, tu workspace y tu proyecto.",
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    },
}


def handle_search_memory(store: MemoryStore, ctx: Context, tool_input: dict, now: datetime) -> str:
    query = str(tool_input.get("query", "")).strip()
    if not query:
        return json.dumps({"error": "query vacía"})
    hits = store.search(query, ctx, now, k=5)
    return json.dumps([{"fact": r.fact, "scope": r.scope.value, "source": r.source,
                        "recorded_at": r.recorded_at.date().isoformat()} for r, _ in hits],
                      ensure_ascii=False)


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

def _demo_extractor(turn_text: str) -> list[Candidate]:
    """Extractor determinista para correr sin API key (simula lo que haría Claude)."""
    canned = {  # orden importa: gana la primera clave que aparece en el turno
        "mermaid": [Candidate("Los diagramas de arquitectura se hacen en Mermaid, no en PlantUML",
                              "architecture_diagrams.tool", "convention", Scope.WORKSPACE, 0.95)],
        "plantuml": [Candidate("Los diagramas de arquitectura se hacen en PlantUML",
                               "architecture_diagrams.tool", "convention", Scope.WORKSPACE, 0.9)],
        "tabs": [Candidate("El equipo indenta con tabs", "code_style.indentation",
                           "convention", Scope.WORKSPACE, 0.8),
                 Candidate("Prefiero respuestas cortas, con código primero",
                           "responses.style", "preference", Scope.USER, 0.85),
                 Candidate("Hace calor hoy", "smalltalk.weather", "finding", Scope.USER, 0.2)],
        "deploy": [Candidate("Los deploys a producción se nombran prod-<servicio>-<fecha>",
                             "deploy.naming_convention", "convention", Scope.WORKSPACE, 0.9)],
        "stripe": [Candidate("La migración de pagos usa Stripe API version 2026-09",
                             "payments_migration.stripe_version", "finding", Scope.PROJECT, 0.85)],
    }
    text = turn_text.lower()
    return next((cands for key, cands in canned.items() if key in text), [])


def main() -> None:
    now = datetime(2026, 11, 30, tzinfo=UTC)
    store = MemoryStore()
    consolidator = Consolidator(store)
    queue = ConsolidationQueue()

    lead = Context("lucia", "acme", project="payments-migration", roles=frozenset({"maintainer"}))
    ana = Context("ana", "acme", project="payments-migration")
    bob = Context("bob", "acme")

    turns = [
        ("Usamos PlantUML para los diagramas de arquitectura.", lead, "conv:1#t2"),
        ("Dejamos de usar PlantUML, de ahora en más Mermaid.", lead, "conv:7#t1"),
        ("Para deploy a prod usamos el nombre prod-<servicio>-<fecha>.", lead, "conv:7#t4"),
        ("En el equipo usamos tabs. A mí dame respuestas cortas. Hace calor hoy.", ana, "conv:9#t1"),
        ("Confirmado: en la migración Stripe va con la version 2026-09.", ana, "conv:9#t3"),
        ("Recordá: Mermaid para los diagramas, no PlantUML.", lead, "conv:12#t1"),
    ]
    extract = _demo_extractor
    if os.environ.get("ANTHROPIC_API_KEY"):
        import anthropic

        extract = claude_extractor(anthropic.Anthropic())
        print(f"(extracción con {EXTRACT_MODEL})\n")

    print("=== Hot path: cada turno solo se encola ===")
    for text, ctx, source in turns:
        queue.enqueue(text, ctx, source)
    print(f"  {len(queue)} turnos en cola, 0 llamadas al LLM en el turno\n")

    print("=== Worker de consolidación (asíncrono) ===")
    report = queue.drain(extract, consolidator, now)
    for name in ("added", "superseded", "duplicates", "discarded", "promotion_requests"):
        print(f"  {name:19} {getattr(report, name)}")
    print()

    print("=== Recuperación automática antes del turno ===")
    for who, ctx, request in (
        ("ana", ana, "dibujá el diagrama de arquitectura del servicio de pagos"),
        ("bob", bob, "dibujá el diagrama de arquitectura del servicio de pagos"),
        ("ana", ana, "estilo de las respuestas"),
        ("bob", bob, "estilo de las respuestas"),
    ):
        block = auto_retrieve(store, ctx, request, now) or "(nada)"
        print(f"  {who} · {request!r}\n    {block.replace(chr(10), chr(10) + '    ')}")
    print()

    print("=== search_memory a mitad de tarea ===")
    print("  ana:", handle_search_memory(store, ana, {"query": "naming deploy producción"}, now))
    print()

    print("=== Ciclo de vida ===")
    print("  ana, hoy, 'stripe version':",
          handle_search_memory(store, ana, {"query": "stripe version migración"}, now))
    later = now + timedelta(days=120)
    print("  ana, 120 días después, 'stripe version':",
          handle_search_memory(store, ana, {"query": "stripe version migración"}, later))
    pending = report.promotion_requests[0] if report.promotion_requests else None
    if pending:
        try:
            promote(store, pending, bob, now)
        except PermissionError as exc:
            print(f"  bob intenta promover {pending}: {exc}")
        promoted = promote(store, pending, lead, now)
        print(f"  lucia promueve → {promoted.scope.value}: {promoted.fact}")
        print("  bob ahora ve:", auto_retrieve(store, bob, "indentación con tabs", now))


if __name__ == "__main__":
    main()
