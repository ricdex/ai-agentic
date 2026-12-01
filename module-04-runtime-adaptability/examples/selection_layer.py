"""
Módulo 4 — Selección sin generación (§4.6)

Un harness toma decenas de decisiones chicas por tarea: ¿qué capability es
relevante? ¿qué memorias entran al contexto? ¿esta tarea necesita el modelo
grande? Son problemas de clasificación, ranking y routing, no de escritura.

Este ejemplo muestra la capa de selección que va ANTES del modelo principal:

1. Clasificar con un espacio de respuestas cerrado (reglas → modelo chico).
2. Rankear candidatos y quedarse con lo que entra en un presupuesto de tokens.
3. Rutear la tarea al modelo que hace falta (o a ninguno).
4. Medir cada selector con datos propios antes de confiar en él.

Corre sin API key. Con ANTHROPIC_API_KEY, el selector de respaldo usa Haiku
con structured outputs (la respuesta solo puede ser una de las etiquetas).

Uso:
    python selection_layer.py
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

SELECTOR_MODEL = os.environ.get("SELECTOR_MODEL", "claude-haiku-5-5")

# Precios ilustrativos por millón de tokens de input; reemplazalos por los vigentes.
MODEL_TIERS: dict[str, dict[str, Any]] = {
    "fast": {"model": "claude-haiku-5-5", "usd_per_mtok_in": 1.0},
    "balanced": {"model": "claude-sonnet-5-5", "usd_per_mtok_in": 3.0},
    "frontier": {"model": "claude-opus-5-5", "usd_per_mtok_in": 5.0},
}


def tokens(text: str) -> int:
    """Estimación barata: ~4 caracteres por token."""
    return max(1, math.ceil(len(text) / 4))


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-záéíóúñü0-9_]+", text.lower()) if len(w) > 2]


# ---------------------------------------------------------------------------
# 1. Clasificación con espacio de respuestas cerrado
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Choice:
    label: str | None          # None = el selector se abstiene
    confidence: float
    selector: str
    scores: dict[str, float] = field(default_factory=dict)


class Selector(Protocol):
    name: str

    def classify(self, text: str, labels: Sequence[str]) -> Choice: ...


class KeywordSelector:
    """Reglas determinísticas: gratis, instantáneas, auditables. Se abstiene si no matchea."""

    name = "reglas"

    def __init__(self, keywords: dict[str, Sequence[str]]):
        self.keywords = {label: [k.lower() for k in ks] for label, ks in keywords.items()}

    def classify(self, text: str, labels: Sequence[str]) -> Choice:
        low = text.lower()
        scores = {
            label: float(sum(k in low for k in self.keywords.get(label, ())))
            for label in labels
        }
        total = sum(scores.values())
        if not total:
            return Choice(None, 0.0, self.name, scores)
        best = max(labels, key=lambda lbl: scores[lbl])
        return Choice(best, scores[best] / total, self.name, scores)


CLASSIFY_SYSTEM = (
    "Sos un clasificador. Elegí exactamente una etiqueta de las permitidas para el texto "
    "y estimá tu confianza entre 0 y 1. No expliques."
)


def classify_schema(labels: Sequence[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "label": {"type": "string", "enum": list(labels)},
            "confidence": {"type": "number"},
        },
        "required": ["label", "confidence"],
        "additionalProperties": False,
    }


class ClaudeSelector:
    """Modelo chico con la respuesta restringida a un enum: no puede inventar etiquetas."""

    name = "haiku"

    def __init__(self, client: Any, model: str = SELECTOR_MODEL):
        self.client, self.model = client, model

    def classify(self, text: str, labels: Sequence[str]) -> Choice:
        response = self.client.messages.create(
            model=self.model, max_tokens=256, system=CLASSIFY_SYSTEM,
            messages=[{"role": "user", "content": f"Etiquetas: {', '.join(labels)}\n\nTexto:\n{text}"}],
            output_config={"format": {"type": "json_schema", "schema": classify_schema(labels)}},
        )
        raw = next((b.text for b in response.content if b.type == "text"), "{}")
        data = json.loads(raw)
        label = data.get("label")
        if label not in labels:   # defensa en profundidad: nunca confiar en un label fuera del enum
            return Choice(None, 0.0, self.name)
        return Choice(label, max(0.0, min(1.0, float(data.get("confidence", 0)))), self.name)


class Cascade:
    """Prueba selectores del más barato al más caro; el primero seguro gana."""

    name = "cascada"

    def __init__(self, selectors: Sequence[Selector], threshold: float = 0.6, fallback: str | None = None):
        self.selectors, self.threshold, self.fallback = list(selectors), threshold, fallback

    def classify(self, text: str, labels: Sequence[str]) -> Choice:
        for sel in self.selectors:
            choice = sel.classify(text, labels)
            if choice.label is not None and choice.confidence >= self.threshold:
                return choice
        return Choice(self.fallback, 0.0, "fallback")


# ---------------------------------------------------------------------------
# 2. Ranking bajo presupuesto: qué candidatos merecen contexto
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Candidate:
    id: str
    text: str


@dataclass(frozen=True)
class Selection:
    chosen: list[tuple[Candidate, float]]
    dropped_low_score: int
    dropped_budget: int
    tokens_used: int
    tokens_all: int


def lexical_score(query: str, text: str) -> float:
    """Fracción de términos de la query presentes en el candidato (0..1)."""
    q = set(_words(query))
    return len(q & set(_words(text))) / len(q) if q else 0.0


def select_within_budget(
    query: str,
    candidates: Sequence[Candidate],
    budget_tokens: int,
    min_score: float = 0.25,
    k: int | None = None,
    score: Callable[[str, str], float] = lexical_score,
) -> Selection:
    """Retrieval dijo qué PODRÍA ser relevante; esto decide qué ENTRA.

    `score` es el slot intercambiable: léxico, embeddings, cross-encoder o un
    modelo de decisión. La política (umbral, k, presupuesto) queda en el harness.
    """
    ranked = sorted(((c, score(query, c.text)) for c in candidates), key=lambda p: -p[1])
    chosen, used, low, over = [], 0, 0, 0
    for cand, s in ranked:
        if s < min_score:
            low += 1
            continue
        cost = tokens(cand.text)
        if used + cost > budget_tokens or (k is not None and len(chosen) >= k):
            over += 1
            continue
        chosen.append((cand, round(s, 3)))
        used += cost
    return Selection(chosen, low, over, used, sum(tokens(c.text) for c in candidates))


# ---------------------------------------------------------------------------
# 3. Routing: tarea → clasificación → capacidad requerida → modelo
# ---------------------------------------------------------------------------

TASK_TYPES = ("faq", "extraccion", "codigo", "analisis")

TASK_KEYWORDS = {
    "faq": ["horario", "cómo reseteo", "contraseña", "precio del plan", "dónde descargo"],
    "extraccion": ["extraé", "extrae", "campos", "factura", "json", "clasificá"],
    "codigo": ["bug", "refactor", "test", "función", "stack trace", "endpoint"],
    "analisis": ["por qué", "compará", "estrategia", "diseñá", "arquitectura", "trade-off"],
}

HIGH_RISK = ("producción", "prod", "pagos", "borrar", "migración", "credenciales")

FAQ_ANSWERS = {
    "horario": "Soporte atiende de 9 a 18 h (GMT-3), lunes a viernes.",
    "contraseña": "Reseteá tu contraseña desde Configuración → Seguridad → Restablecer.",
}


@dataclass(frozen=True)
class Route:
    task_type: str
    tier: str | None           # None = no hace falta un LLM
    model: str | None
    reason: str


class ModelRouter:
    def __init__(self, classifier: Selector, faq: dict[str, str] | None = None):
        self.classifier, self.faq = classifier, faq if faq is not None else FAQ_ANSWERS

    def route(self, task: str) -> Route:
        choice = self.classifier.classify(task, TASK_TYPES)
        task_type = choice.label or "analisis"   # ante la duda, el tipo más capaz
        low = task.lower()
        risky = any(word in low for word in HIGH_RISK)
        long_input = tokens(task) > 2_000

        if task_type == "faq" and not risky:
            hit = next((k for k in self.faq if k in low), None)
            if hit:
                return Route(task_type, None, None, f"respuesta fija para '{hit}': sin LLM")
            return Route(task_type, "fast", MODEL_TIERS["fast"]["model"], "FAQ sin plantilla")
        if risky:
            return Route(task_type, "frontier", MODEL_TIERS["frontier"]["model"], "toca algo de alto riesgo")
        if task_type == "extraccion":
            return Route(task_type, "fast", MODEL_TIERS["fast"]["model"], "salida estructurada acotada")
        if task_type == "codigo" and not long_input:
            return Route(task_type, "balanced", MODEL_TIERS["balanced"]["model"], "código acotado")
        return Route(task_type, "frontier", MODEL_TIERS["frontier"]["model"], "razonamiento abierto o input largo")


# ---------------------------------------------------------------------------
# 4. Medir el selector con datos propios
# ---------------------------------------------------------------------------

@dataclass
class SelectorReport:
    name: str
    accuracy: float
    abstained: int
    avg_latency_ms: float
    confusion: Counter = field(default_factory=Counter)

    def line(self) -> str:
        return (f"{self.name:<8} accuracy={self.accuracy:.0%}  abstenciones={self.abstained}  "
                f"latencia≈{self.avg_latency_ms:.2f} ms")


def evaluate_selector(selector: Selector, dataset: Sequence[tuple[str, str]],
                      labels: Sequence[str]) -> SelectorReport:
    hits = abstained = 0
    confusion: Counter = Counter()
    start = time.perf_counter()
    for text, expected in dataset:
        got = selector.classify(text, labels).label
        if got is None:
            abstained += 1
        hits += got == expected
        if got != expected:
            confusion[(expected, got)] += 1
    elapsed_ms = (time.perf_counter() - start) * 1000
    n = max(1, len(dataset))
    return SelectorReport(selector.name, hits / n, abstained, elapsed_ms / n, confusion)


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

DATASET = [
    ("¿Cuál es el horario de soporte?", "faq"),
    ("¿Cómo reseteo mi contraseña?", "faq"),
    ("Extraé los campos de esta factura en JSON", "extraccion"),
    ("Clasificá estos 200 tickets por producto", "extraccion"),
    ("Hay un bug en la función de descuentos, el test falla", "codigo"),
    ("Refactor del endpoint de usuarios", "codigo"),
    ("Compará dos estrategias de caché y sus trade-off", "analisis"),
    ("¿Por qué cayó la conversión en marzo?", "analisis"),
    ("Necesito saber cuánto cuesta el plan Pro", "faq"),
    ("Pasame el total y la fecha de este recibo", "extraccion"),
]

MEMORY_CANDIDATES = [
    Candidate("m1", "El equipo despliega a producción con GitHub Actions, nunca a mano"),
    Candidate("m2", "Los diagramas del proyecto se hacen en Mermaid"),
    Candidate("m3", "El deploy a producción requiere aprobación de un maintainer"),
    Candidate("m4", "Lucía prefiere respuestas cortas en español"),
    Candidate("m5", "La base de staging se resetea los lunes"),
    Candidate("m6", "Rollback de producción: revertir el tag y re-ejecutar el pipeline de deploy"),
] + [Candidate(f"n{i}", f"Nota histórica {i} sobre reuniones de planificación del Q{i % 4 + 1}") for i in range(34)]


def main() -> None:
    print("=== 1. Clasificar: ¿quién decide el tipo de tarea? ===")
    rules = KeywordSelector(TASK_KEYWORDS)
    report = evaluate_selector(rules, DATASET, TASK_TYPES)
    print(report.line())
    for (expected, got), n in report.confusion.items():
        print(f"   esperado={expected:<10} obtenido={got}  ×{n}")

    selectors: list[Selector] = [rules]
    if os.environ.get("ANTHROPIC_API_KEY"):
        import anthropic

        llm = ClaudeSelector(anthropic.Anthropic())
        print(evaluate_selector(llm, DATASET, TASK_TYPES).line())
        selectors.append(llm)
        cascade = Cascade(selectors, threshold=0.6)
        print(evaluate_selector(cascade, DATASET, TASK_TYPES).line())
    else:
        print("   (sin ANTHROPIC_API_KEY: se omite el selector Haiku y la cascada)")

    print("\n=== 2. Rankear: 40 memorias recuperadas, ¿cuáles entran? ===")
    query = "cómo hago rollback del deploy a producción"
    sel = select_within_budget(query, MEMORY_CANDIDATES, budget_tokens=60, min_score=0.3)
    for cand, score in sel.chosen:
        print(f"   {cand.id}  {score:.2f}  {cand.text}")
    print(f"   descartadas por score bajo: {sel.dropped_low_score}, por presupuesto: {sel.dropped_budget}")
    print(f"   tokens inyectados: {sel.tokens_used} de {sel.tokens_all} recuperados")

    print("\n=== 3. Rutear: ¿esta tarea necesita el modelo grande? ===")
    router = ModelRouter(Cascade(selectors, threshold=0.6, fallback="analisis"))
    for task in [
        "¿Cuál es el horario de soporte?",
        "Extraé los campos de esta factura en JSON",
        "Hay un bug en la función de descuentos",
        "Hay un bug en el endpoint de pagos en producción",
        "Diseñá la arquitectura de colas para el nuevo checkout",
    ]:
        r = router.route(task)
        print(f"   {task[:52]:<52} → {r.model or 'sin LLM':<18} ({r.reason})")


if __name__ == "__main__":
    main()
