"""
Módulo 12 — Ejemplo 4: Estado durable — pausar, esperar y reanudar

Cuando un agente trabaja minutos, horas o días, se rompe la suposición
"un request HTTP = una tarea". La tarea necesita estado durable:

    objetivo, plan, pasos completados, artefactos, acción pendiente,
    aprobaciones, fallas y checkpoints

y moverse entre estados sin perder nada:

    running → waiting_api → running
            → waiting_human → running → completed
            → failed

Se parece menos a un chatbot y más a un workflow runtime (Step Functions,
Temporal, Durable Functions): un sistema distribuido con estado, con un LLM
dentro del loop de control.

Este ejemplo implementa lo mínimo para entender el patrón:
  - Checkpoint después de cada paso, en un store durable (archivos JSON con
    escritura atómica y control de concurrencia optimista).
  - Idempotencia por paso: cada llamada lleva una clave `task_id:paso`.
    El checkpoint solo da "at-least-once": si el proceso muere DESPUÉS del
    efecto y ANTES del checkpoint, el paso se reintenta. Para no duplicar
    el efecto, la API externa tiene que respetar esa clave (Idempotency-Key).
  - Pausa por aprobación (la impone la política, Módulo 5) y por pregunta
    del agente (ask_human, Módulo 2 §2.3). Ambas emiten un mensaje a la
    superficie de origen por un outbox y la decisión reanuda la tarea.
  - Errores transitorios → waiting_api con backoff; agotados → failed.

El "plan" acá es una lista fija de pasos para que sea determinista. En un
agente real, el LLM produce los pasos; el runtime es el mismo.

Uso:
    python 04_durable_tasks.py
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

RUNNING, WAITING_API, WAITING_HUMAN = "running", "waiting_api", "waiting_human"
COMPLETED, FAILED = "completed", "failed"

TRANSITIONS: dict[str, set[str]] = {
    RUNNING: {WAITING_API, WAITING_HUMAN, COMPLETED, FAILED},
    WAITING_API: {RUNNING, FAILED},
    WAITING_HUMAN: {RUNNING, FAILED},
    COMPLETED: set(),
    FAILED: set(),
}


class InvalidTransition(RuntimeError):
    pass


class VersionConflict(RuntimeError):
    """Otro worker guardó la tarea antes: recargá y reintentá."""


class TransientError(Exception):
    """Falla recuperable de una API externa (429, 5xx, timeout)."""


@dataclass
class Step:
    """Un paso del plan. kind: "tool" (ejecuta) o "ask" (pregunta al humano)."""

    kind: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    question: str = ""
    options: list[str] = field(default_factory=list)


@dataclass
class Task:
    id: str
    goal: str
    plan: list[Step]
    origin: dict[str, str]                    # {"surface": "slack", "conversation": "C1"}
    status: str = RUNNING
    cursor: int = 0                           # próximo paso a ejecutar
    completed: dict[str, Any] = field(default_factory=dict)   # idempotency_key → resultado
    artifacts: dict[str, Any] = field(default_factory=dict)
    pending: dict[str, Any] | None = None
    approvals: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    retry_at: str | None = None
    attempts: int = 0
    checkpoints: int = 0
    version: int = 0

    def step_key(self, index: int) -> str:
        return f"{self.id}:{index}"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, default=str)

    @classmethod
    def from_json(cls, text: str) -> Task:
        data = json.loads(text)
        data["plan"] = [Step(**s) for s in data["plan"]]
        return cls(**data)


def transition(task: Task, new_status: str) -> None:
    if new_status not in TRANSITIONS[task.status]:
        raise InvalidTransition(f"{task.status} → {new_status} no está permitido")
    task.status = new_status


def fingerprint(step: Step) -> str:
    payload = json.dumps({"name": step.name, "args": step.args}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Store durable (adaptador). En producción: DynamoDB con condition expression,
# Postgres con `WHERE version = $n`, o directamente Step Functions/Temporal.
# ---------------------------------------------------------------------------

class FileTaskStore:
    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, task_id: str) -> Path:
        return self.dir / f"{task_id}.json"

    def load(self, task_id: str) -> Task:
        return Task.from_json(self._path(task_id).read_text())

    def save(self, task: Task) -> None:
        """Escritura atómica + concurrencia optimista: solo se guarda si nadie
        más avanzó la versión desde que la leímos."""
        path = self._path(task.id)
        if path.exists() and Task.from_json(path.read_text()).version != task.version:
            raise VersionConflict(task.id)
        task.version += 1
        task.checkpoints += 1
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        with os.fdopen(fd, "w") as fh:
            fh.write(task.to_json())
        os.replace(tmp, path)  # atómico: nunca queda un archivo a medio escribir

    def all(self) -> list[Task]:
        return [Task.from_json(p.read_text()) for p in sorted(self.dir.glob("*.json"))]


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------

Executor = Callable[[str, dict[str, Any], str], Any]   # (tool, args, idempotency_key) → resultado
ApprovalPolicy = Callable[[str, dict[str, Any]], str | None]  # motivo si requiere aprobación
Outbox = Callable[[dict[str, Any]], None]               # mensaje hacia la superficie de origen


class DurableRuntime:
    def __init__(self, store: FileTaskStore, execute: Executor, needs_approval: ApprovalPolicy,
                 outbox: Outbox, max_attempts: int = 3,
                 backoff: timedelta = timedelta(seconds=30)) -> None:
        self.store = store
        self.execute = execute
        self.needs_approval = needs_approval
        self.outbox = outbox
        self.max_attempts = max_attempts
        self.backoff = backoff

    # -- entrada -----------------------------------------------------------

    def start(self, task: Task, now: datetime) -> Task:
        self.store.save(task)
        return self.advance(task.id, now)

    def advance(self, task_id: str, now: datetime) -> Task:
        """Avanza la tarea hasta que termine o tenga que esperar.
        Idempotente: se puede llamar de nuevo después de un crash."""
        task = self.store.load(task_id)
        while task.status == RUNNING and task.cursor < len(task.plan):
            index, step = task.cursor, task.plan[task.cursor]
            key = task.step_key(index)

            if key in task.completed:          # ya se hizo antes de un crash
                task.cursor += 1
                continue

            if step.kind == "ask":
                if key not in task.artifacts:
                    return self._wait_human(task, {
                        "type": "question", "task_id": task.id, "step": index,
                        "question": step.question, "options": step.options})
                task.completed[key] = task.artifacts[key]
                task.cursor += 1
                self.store.save(task)
                continue

            reason = self.needs_approval(step.name, step.args)
            approved = any(a["step"] == index and a["approved"] for a in task.approvals)
            if reason and not approved:
                return self._wait_human(task, {
                    "type": "pending_action", "task_id": task.id, "step": index,
                    "tool": step.name, "args": step.args, "reason": reason,
                    "fingerprint": fingerprint(step)})

            try:
                result = self.execute(step.name, step.args, key)
            except TransientError as exc:
                return self._wait_api(task, index, str(exc), now)
            task.completed[key] = result
            task.cursor += 1
            task.attempts = 0
            self.store.save(task)               # checkpoint después de cada paso

        if task.status == RUNNING:
            transition(task, COMPLETED)
            task.pending = None
            self.store.save(task)
            self.outbox({"type": "done", "task_id": task.id, "origin": task.origin,
                         "results": list(task.completed.values())})
        return task

    # -- esperas -----------------------------------------------------------

    def _wait_human(self, task: Task, message: dict[str, Any]) -> Task:
        transition(task, WAITING_HUMAN)
        task.pending = message
        self.store.save(task)
        self.outbox({**message, "origin": task.origin})
        return task

    def _wait_api(self, task: Task, index: int, error: str, now: datetime) -> Task:
        task.attempts += 1
        task.failures.append({"step": index, "error": error, "at": now.isoformat()})
        if task.attempts >= self.max_attempts:
            transition(task, FAILED)
            self.store.save(task)
            self.outbox({"type": "failed", "task_id": task.id, "origin": task.origin,
                         "error": f"{error} (tras {task.attempts} intentos)"})
            return task
        transition(task, WAITING_API)
        task.retry_at = (now + self.backoff * 2 ** (task.attempts - 1)).isoformat()
        self.store.save(task)
        return task

    # -- reanudación -------------------------------------------------------

    def on_decision(self, task_id: str, approved: bool, fp: str, actor: str,
                    now: datetime) -> Task:
        task = self.store.load(task_id)
        pending = task.pending or {}
        if task.status != WAITING_HUMAN or pending.get("type") != "pending_action":
            raise InvalidTransition(f"{task_id} no espera una aprobación")
        if fp != pending["fingerprint"]:
            raise PermissionError("la decisión no corresponde a la acción pendiente")
        task.approvals.append({"step": pending["step"], "approved": approved,
                               "actor": actor, "at": now.isoformat()})
        task.pending = None
        if not approved:
            transition(task, FAILED)
            self.store.save(task)
            self.outbox({"type": "failed", "task_id": task.id, "origin": task.origin,
                         "error": f"{actor} rechazó {pending['tool']}"})
            return task
        transition(task, RUNNING)
        self.store.save(task)
        return self.advance(task_id, now)

    def on_answer(self, task_id: str, answer: str, actor: str, now: datetime) -> Task:
        task = self.store.load(task_id)
        pending = task.pending or {}
        if task.status != WAITING_HUMAN or pending.get("type") != "question":
            raise InvalidTransition(f"{task_id} no espera una respuesta")
        if pending["options"] and answer not in pending["options"]:
            raise ValueError(f"respuesta inválida: {answer}; opciones: {pending['options']}")
        task.artifacts[task.step_key(pending["step"])] = {"answer": answer, "by": actor}
        task.pending = None
        transition(task, RUNNING)
        self.store.save(task)
        return self.advance(task_id, now)

    def tick(self, now: datetime) -> list[str]:
        """Lo llama un scheduler (EventBridge, cron): reanuda las esperas vencidas."""
        resumed = []
        for task in self.store.all():
            if task.status == WAITING_API and task.retry_at and datetime.fromisoformat(task.retry_at) <= now:
                transition(task, RUNNING)
                task.retry_at = None
                self.store.save(task)
                self.advance(task.id, now)
                resumed.append(task.id)
        return resumed


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

class SimulatedCrash(Exception):
    pass


class IdempotentAPI:
    """Simula una API externa que respeta Idempotency-Key (como Stripe o
    muchas APIs de pagos/deploy): la misma clave devuelve el mismo resultado
    sin repetir el efecto."""

    def __init__(self) -> None:
        self.ledger: dict[str, Any] = {}
        self.effects: list[str] = []

    def call(self, tool: str, key: str) -> Any:
        if key in self.ledger:
            return self.ledger[key]
        self.effects.append(tool)
        self.ledger[key] = {"tool": tool, "ok": True}
        return self.ledger[key]


def demo_plan() -> list[Step]:
    return [
        Step("tool", "deploy.build", {"service": "payments-api", "version": "4.7.2"}),
        Step("ask", "ask_human", question="¿Despliego en staging o en production?",
             options=["staging", "production"]),
        Step("tool", "deploy.rollout", {"service": "payments-api", "version": "4.7.2", "pods": 3}),
        Step("tool", "status.notify", {"channel": "#deploys"}),
    ]


def main() -> None:
    now = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    api = IdempotentAPI()
    crash_after = {"deploy.build"}
    flaky = {"status.notify": 1}

    def execute(tool: str, args: dict, key: str) -> Any:
        if flaky.get(tool, 0) > 0:
            flaky[tool] -= 1
            raise TransientError("503 Service Unavailable")
        result = api.call(tool, key)          # el efecto ocurre acá
        if tool in crash_after:               # ...y el proceso muere antes del checkpoint
            crash_after.discard(tool)
            raise SimulatedCrash(tool)
        return result

    outbox: list[dict] = []

    def policy(tool: str, args: dict) -> str | None:
        return "rollout a producción" if tool == "deploy.rollout" else None

    with tempfile.TemporaryDirectory() as tmp:
        store = FileTaskStore(Path(tmp))
        task = Task("t-001", "Desplegar payments-api 4.7.2", demo_plan(),
                    origin={"surface": "slack", "conversation": "C-deploys"})

        print("=== 1. Arranca la tarea; el proceso muere después del efecto del primer paso ===")
        runtime = DurableRuntime(store, execute, policy, outbox.append)
        try:
            runtime.start(task, now)
        except SimulatedCrash:
            print(f"  crash · estado en el store: {store.load('t-001').status}, "
                  f"cursor={store.load('t-001').cursor}")

        print("\n=== 2. Otro worker reanuda desde el checkpoint ===")
        runtime = DurableRuntime(store, execute, policy, outbox.append)   # proceso nuevo
        task = runtime.advance("t-001", now)
        print(f"  estado: {task.status} · pregunta: {outbox[-1]['question']} {outbox[-1]['options']}")

        print("\n=== 3. El humano responde (horas después, desde Slack) ===")
        task = runtime.on_answer("t-001", "production", "lucia", now + timedelta(hours=3))
        msg = outbox[-1]
        print(f"  estado: {task.status} · acción pendiente: {msg['tool']} ({msg['reason']})")

        print("\n=== 4. Aprobación con fingerprint; el paso siguiente falla con 503 ===")
        task = runtime.on_decision("t-001", True, msg["fingerprint"], "lucia", now + timedelta(hours=4))
        print(f"  estado: {task.status} · retry_at: {task.retry_at} · fallas: {len(task.failures)}")

        print("\n=== 5. El scheduler reanuda cuando vence el backoff ===")
        print(f"  tick antes de tiempo: {runtime.tick(now + timedelta(hours=4))}")
        print(f"  tick después:         {runtime.tick(now + timedelta(hours=5))}")
        final = store.load("t-001")
        print(f"  estado final: {final.status} · checkpoints: {final.checkpoints} · "
              f"aprobaciones: {[(a['actor'], a['approved']) for a in final.approvals]}")
        print(f"  efectos en la API externa: {api.effects}  (deploy.build se pidió 2 veces, ocurrió 1)")
        print(f"  mensajes al outbox: {[m['type'] for m in outbox]}")


if __name__ == "__main__":
    main()
