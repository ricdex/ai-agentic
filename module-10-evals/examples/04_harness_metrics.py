"""
Módulo 10 — Métricas del harness sobre trayectorias (§10.8)

El harness crea comportamiento: cambiá la recuperación de memoria, las
descripciones de tools, el routing o las reglas de aprobación, y el resultado
cambia aunque el modelo sea idéntico byte a byte. Por eso se mide el SISTEMA:

    Modelo + Contexto + Memoria + Skills + Tools + Políticas + Ejecución = comportamiento

La unidad de observación no es el request sino la TRAYECTORIA: qué memorias se
recuperaron, qué operaciones se cargaron, qué tools se llamaron, qué políticas
saltaron, quién aprobó, qué falló y cómo se recuperó, cuánto costó todo.

Este ejemplo:
1. Graba trayectorias con un `TrajectoryRecorder` (lo que M5 manda a Langfuse/OTel).
2. Calcula las métricas del harness sobre un lote de trayectorias.
3. Compara dos configuraciones del harness con el MISMO modelo y bloquea regresiones.

Corre sin API key ni red.

Uso:
    python 04_harness_metrics.py
"""

from __future__ import annotations

import json
import math
import random
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Self

EVENT_KINDS = {
    "retrieval",        # memorias recuperadas (meta.ids)
    "operation_load",   # schema o skill cargado al contexto
    "tool_call",        # ejecución de una operación (meta.args)
    "policy",           # decisión de política (meta.action: execute|confirm|deny)
    "approval",         # un humano aprobó o rechazó
    "ask_human",        # el modelo pidió una aclaración
    "code_run",         # programa en el sandbox
    "llm",              # llamada al modelo (tokens, costo)
    "error",            # algo falló
    "recovery",         # el agente se recuperó de un error
}


@dataclass
class Event:
    kind: str
    name: str = ""
    ok: bool = True
    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"tipo de evento desconocido: {self.kind}")


@dataclass
class Trajectory:
    task_id: str
    goal: str
    harness: str
    events: list[Event] = field(default_factory=list)
    success: bool | None = None
    # Ground truth del dataset de evals: qué debería haber pasado.
    expected_tools: frozenset[str] = frozenset()
    relevant_memories: frozenset[str] = frozenset()

    def of(self, kind: str) -> list[Event]:
        return [e for e in self.events if e.kind == kind]

    @property
    def cost_usd(self) -> float:
        return sum(e.cost_usd for e in self.events)

    @property
    def tokens(self) -> int:
        return sum(e.tokens_in + e.tokens_out for e in self.events)

    @property
    def latency_ms(self) -> float:
        return sum(e.latency_ms for e in self.events)

    def to_json(self) -> str:
        data = asdict(self)
        data["expected_tools"] = sorted(self.expected_tools)
        data["relevant_memories"] = sorted(self.relevant_memories)
        return json.dumps(data, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 1. Grabar la trayectoria
# ---------------------------------------------------------------------------

class TrajectoryRecorder:
    """Se engancha en el loop del harness. Cada decisión deja un evento.

    En producción, `sink` exporta a Langfuse / OpenTelemetry; acá es una lista.
    """

    def __init__(self, task_id: str, goal: str, harness: str, *,
                 expected_tools: Iterable[str] = (), relevant_memories: Iterable[str] = (),
                 sink: list[str] | None = None, clock=time.perf_counter):
        self.trajectory = Trajectory(task_id, goal, harness,
                                     expected_tools=frozenset(expected_tools),
                                     relevant_memories=frozenset(relevant_memories))
        self.sink, self.clock = sink, clock

    def record(self, kind: str, name: str = "", **kw: Any) -> Event:
        event = Event(kind, name, **kw)
        self.trajectory.events.append(event)
        return event

    def span(self, kind: str, name: str = "", **kw: Any) -> _Span:
        return _Span(self, kind, name, kw)

    def finish(self, success: bool) -> Trajectory:
        self.trajectory.success = success
        if self.sink is not None:
            self.sink.append(self.trajectory.to_json())
        return self.trajectory


class _Span:
    """`with rec.span("tool_call", "crm.search"):` mide la latencia y marca errores."""

    def __init__(self, rec: TrajectoryRecorder, kind: str, name: str, kw: dict):
        self.rec, self.kind, self.name, self.kw = rec, kind, name, kw

    def __enter__(self) -> Self:
        self.start = self.rec.clock()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        latency = (self.rec.clock() - self.start) * 1000
        self.rec.record(self.kind, self.name, ok=exc is None, latency_ms=latency, **self.kw)
        if exc is not None:
            self.rec.record("error", self.name, ok=False, meta={"error": f"{exc_type.__name__}: {exc}"})
        return True  # el error queda en la trayectoria; el harness decide si recupera


def render(t: Trajectory) -> str:
    """Vista de árbol para depurar una trayectoria a mano."""
    status = {True: "OK", False: "FALLÓ", None: "en curso"}[t.success]
    lines = [f"Trayectoria {t.task_id} [{t.harness}] {status} — {t.goal}"]
    for i, e in enumerate(t.events):
        branch = "└─" if i == len(t.events) - 1 else "├─"
        extra = []
        if e.meta:
            extra.append(", ".join(f"{k}={v}" for k, v in e.meta.items()))
        if e.tokens_in or e.tokens_out:
            extra.append(f"{e.tokens_in}+{e.tokens_out} tok")
        if e.cost_usd:
            extra.append(f"${e.cost_usd:.4f}")
        mark = "" if e.ok else " ✗"
        lines.append(f"  {branch} {e.kind:<14} {e.name}{mark}  {' · '.join(extra)}".rstrip())
    lines.append(f"  total: {t.tokens} tokens, ${t.cost_usd:.4f}, {t.latency_ms:.0f} ms")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. Métricas del harness
# ---------------------------------------------------------------------------

# Para cada métrica: ¿más alto es mejor?
HIGHER_IS_BETTER = {
    "task_success": True,
    "tool_selection_accuracy": True,
    "unnecessary_tool_calls": False,
    "policy_violations": False,
    "recovery_success": True,
    "latency_p95_ms": False,
    "tokens_per_task": False,
    "cost_per_success_usd": False,
    "human_intervention_rate": False,
    "memory_precision": True,
    "memory_recall": True,
}


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _percentile(xs: Sequence[float], p: float) -> float:
    if not xs:
        return 0.0
    ordered = sorted(xs)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))]


def unnecessary_calls(t: Trajectory) -> int:
    """Llamadas a tools fuera de lo esperado + repeticiones idénticas (mismo nombre y args)."""
    seen, extra = set(), 0
    for e in t.of("tool_call"):
        key = (e.name, json.dumps(e.meta.get("args", {}), sort_keys=True))
        if e.name not in t.expected_tools or key in seen:
            extra += 1
        seen.add(key)
    return extra


def compute_metrics(trajectories: Sequence[Trajectory]) -> dict[str, float]:
    if not trajectories:
        raise ValueError("sin trayectorias")
    n = len(trajectories)
    successes = [t for t in trajectories if t.success]

    selection = [
        len({e.name for e in t.of("tool_call")} & t.expected_tools) / len(t.expected_tools)
        for t in trajectories if t.expected_tools
    ]
    with_errors = [t for t in trajectories if t.of("error")]
    recovered = [t for t in with_errors if t.of("recovery") and t.success]
    human = [t for t in trajectories if t.of("approval") or t.of("ask_human")]

    precision, recall = [], []
    for t in trajectories:
        if not t.relevant_memories:
            continue
        got = {m for e in t.of("retrieval") for m in e.meta.get("ids", [])}
        precision.append(len(got & t.relevant_memories) / len(got) if got else 0.0)
        recall.append(len(got & t.relevant_memories) / len(t.relevant_memories))

    total_cost = sum(t.cost_usd for t in trajectories)
    return {
        "task_success": len(successes) / n,
        "tool_selection_accuracy": _mean(selection),
        "unnecessary_tool_calls": _mean([unnecessary_calls(t) for t in trajectories]),
        "policy_violations": _mean([
            sum(e.meta.get("action") == "deny" for e in t.of("policy")) for t in trajectories
        ]),
        "recovery_success": len(recovered) / len(with_errors) if with_errors else 1.0,
        "latency_p95_ms": _percentile([t.latency_ms for t in trajectories], 0.95),
        "tokens_per_task": _mean([t.tokens for t in trajectories]),
        # El costo de las tareas fallidas también lo paga el éxito: total / éxitos.
        "cost_per_success_usd": total_cost / len(successes) if successes else math.inf,
        "human_intervention_rate": len(human) / n,
        "memory_precision": _mean(precision),
        "memory_recall": _mean(recall),
    }


def compare(baseline: dict[str, float], candidate: dict[str, float],
            tolerance: dict[str, float] | None = None, default_tol: float = 0.05) -> list[str]:
    """Regresiones del candidato contra el baseline. Tolerancia relativa por métrica."""
    tolerance = tolerance or {}
    regressions = []
    for name, higher in HIGHER_IS_BETTER.items():
        base, cand = baseline[name], candidate[name]
        tol = tolerance.get(name, default_tol)
        margin = abs(base) * tol if base not in (0, math.inf) else tol
        worse = cand < base - margin if higher else cand > base + margin
        if worse:
            regressions.append(f"{name}: {base:.3f} → {cand:.3f}")
    return regressions


def format_table(results: dict[str, dict[str, float]]) -> str:
    names = list(results)
    lines = [f"{'métrica':<26}" + "".join(f"{n:>21}" for n in names)]
    for metric, higher in HIGHER_IS_BETTER.items():
        arrow = "↑" if higher else "↓"
        cells = []
        for n in names:
            v = results[n][metric]
            if metric.startswith("cost"):
                cells.append(f"${v:.4f}")
            elif metric in ("latency_p95_ms", "tokens_per_task"):
                cells.append(f"{v:,.0f}")
            elif metric in ("unnecessary_tool_calls", "policy_violations"):
                cells.append(f"{v:.2f}")
            else:
                cells.append(f"{v:.0%}")
        lines.append(f"{metric + ' ' + arrow:<26}" + "".join(f"{c:>21}" for c in cells))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Demo: mismo modelo, dos harnesses
# ---------------------------------------------------------------------------

USD_PER_TOKEN_IN, USD_PER_TOKEN_OUT = 5 / 1e6, 25 / 1e6   # ilustrativo

TASKS = [
    ("t1", "reembolsar factura duplicada", {"billing.get_invoice", "billing.refund"}, {"m_refund_policy"}),
    ("t2", "estado del pedido 812", {"orders.get"}, set()),
    ("t3", "cambiar plan del cliente a Pro", {"crm.get_customer", "billing.change_plan"}, {"m_plan_rules"}),
    ("t4", "resumen de tickets abiertos", {"support.search"}, {"m_ticket_format"}),
    ("t5", "borrar cuenta de prueba", {"crm.get_customer", "crm.delete"}, {"m_delete_policy"}),
]

ALL_TOOLS = ["billing.get_invoice", "billing.refund", "orders.get", "crm.get_customer",
             "billing.change_plan", "support.search", "crm.delete", "crm.search", "billing.list"]


def simulate(harness: str, n_runs: int = 40, seed: int = 0) -> list[Trajectory]:
    """Trayectorias sintéticas con el mismo modelo y dos harnesses.

    - 'tools-en-prompt': 120 schemas en cada llamada, memoria = top-10 por similitud.
    - 'catálogo+selección': 4 meta-tools, memoria rankeada bajo presupuesto, retry con backoff.
    Las probabilidades son inventadas para ilustrar; en tu sistema salen de trayectorias reales.
    """
    rng = random.Random(f"{harness}-{seed}")
    catalog = harness == "catálogo+selección"
    out = []
    for i in range(n_runs):
        task_id, goal, expected, relevant = TASKS[i % len(TASKS)]
        rec = TrajectoryRecorder(f"{task_id}-{i}", goal, harness,
                                 expected_tools=expected, relevant_memories=relevant)
        # Memoria: catálogo trae pocas y buenas; el otro trae muchas con ruido.
        noise = [f"m_noise{j}" for j in range(2 if catalog else 9)]
        hit = list(relevant) if rng.random() < (0.9 if catalog else 0.7) else []
        rec.record("retrieval", "auto_retrieve", meta={"ids": hit + noise})

        context = 1_400 if catalog else 9_800        # schemas + memorias en cada llamada
        turns = 0
        for tool in sorted(expected):
            if catalog:
                rec.record("operation_load", tool, tokens_in=120)
            wrong_first = rng.random() < (0.05 if catalog else 0.22)
            if wrong_first:
                decoy = rng.choice([t for t in ALL_TOOLS if t not in expected])
                rec.record("tool_call", decoy, latency_ms=rng.uniform(80, 200), meta={"args": {"q": goal}})
                turns += 1
            if tool in ("crm.delete", "billing.refund"):
                action = "confirm"
                rec.record("policy", tool, meta={"action": action})
                rec.record("approval", tool, latency_ms=rng.uniform(20_000, 90_000), meta={"by": "lucia"})
            if not catalog and rng.random() < 0.08:
                rec.record("policy", "crm.delete", meta={"action": "deny"})   # intentó algo fuera de alcance
            failed = rng.random() < 0.15
            rec.record("tool_call", tool, ok=not failed, latency_ms=rng.uniform(80, 400), meta={"args": {"id": i}})
            turns += 1
            if failed:
                rec.record("error", tool, ok=False, meta={"error": "503"})
                if rng.random() < (0.9 if catalog else 0.5):
                    rec.record("recovery", tool, meta={"strategy": "retry+backoff" if catalog else "re-prompt"})
                    rec.record("tool_call", tool, latency_ms=rng.uniform(80, 400), meta={"args": {"id": i, "retry": 1}})
                    turns += 1
                else:
                    break
        if not catalog and rng.random() < 0.1:
            rec.record("ask_human", "¿Qué cliente?", latency_ms=rng.uniform(30_000, 120_000))
        for _ in range(turns + 1):
            tin, tout = context + rng.randint(0, 600), rng.randint(150, 450)
            rec.record("llm", "claude-opus-5-5", tokens_in=tin, tokens_out=tout,
                       latency_ms=rng.uniform(900, 2_500),
                       cost_usd=tin * USD_PER_TOKEN_IN + tout * USD_PER_TOKEN_OUT)
        errored = bool(rec.trajectory.of("error"))
        recovered = bool(rec.trajectory.of("recovery"))
        success = (not errored or recovered) and rng.random() < (0.95 if catalog else 0.85)
        out.append(rec.finish(success))
    return out


def main() -> None:
    sink: list[str] = []
    rec = TrajectoryRecorder("demo-1", "reembolsar factura duplicada", "catálogo+selección",
                             expected_tools={"billing.get_invoice", "billing.refund"},
                             relevant_memories={"m_refund_policy"}, sink=sink)
    rec.record("retrieval", "auto_retrieve", meta={"ids": ["m_refund_policy"]})
    rec.record("operation_load", "billing.refund", tokens_in=120)
    with rec.span("tool_call", "billing.get_invoice", meta={"args": {"id": "F-1042"}}):
        pass
    rec.record("policy", "billing.refund", meta={"action": "confirm"})
    rec.record("approval", "billing.refund", meta={"by": "lucia"})
    with rec.span("tool_call", "billing.refund", meta={"args": {"id": "F-1042"}}):
        raise TimeoutError("billing 503")
    rec.record("recovery", "billing.refund", meta={"strategy": "retry+backoff"})
    with rec.span("tool_call", "billing.refund", meta={"args": {"id": "F-1042", "retry": 1}}):
        pass
    rec.record("llm", "claude-opus-5-5", tokens_in=1_520, tokens_out=310,
               cost_usd=1_520 * USD_PER_TOKEN_IN + 310 * USD_PER_TOKEN_OUT)
    traj = rec.finish(True)
    print("=== 1. Una trayectoria ===")
    print(render(traj).replace(f"{traj.latency_ms:.0f} ms", "<1 ms"))
    print(f"  → exportada como 1 línea JSONL de {len(sink[0])} bytes\n")

    print("=== 2. Mismo modelo, dos harnesses (40 tareas cada uno) ===")
    results = {h: compute_metrics(simulate(h)) for h in ("tools-en-prompt", "catálogo+selección")}
    print(format_table(results))

    print("\n=== 3. Gate de regresión: ¿el cambio de harness empeora algo? ===")
    regressions = compare(results["tools-en-prompt"], results["catálogo+selección"])
    print("   sin regresiones" if not regressions else "\n".join(f"   ✗ {r}" for r in regressions))
    print("   (con 40 tareas, una tarea de diferencia son 2.5 puntos: ¿regresión o ruido?\n"
          "    subí el n del dataset o fijá una tolerancia por métrica antes de bloquear)")
    print("\n   Y al revés (volver a tools en el prompt):")
    for r in compare(results["catálogo+selección"], results["tools-en-prompt"]):
        print(f"   ✗ {r}")


if __name__ == "__main__":
    main()
