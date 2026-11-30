"""
Módulo 2 — Ejemplo 4: Code execution — el agente escribe el programa

El loop clásico alterna modelo → tool → modelo → tool. Para 5 pasos está bien.
Para "500 clientes × facturas × tickets" es lento, caro y frágil: cada
llamada es un round trip al modelo y cada resultado se acumula en el contexto.

Alternativa: el modelo escribe UN programa que llama a las tools; un sandbox
lo ejecuta y solo el resultado final vuelve al modelo.

    modelo ──run_code(código)──▶ sandbox ──tools.crm.search_customers()──▶ harness
                                    │  (loops, filtros, agregaciones)        │ política,
                                    │                                        │ credenciales
                                    ◀──────────── resultado ─────────────────┘
    modelo ◀── solo el resultado final

Diseño del sandbox de este ejemplo:
  - Proceso aparte (`python -I`), directorio temporal, entorno vacío (sin
    secretos), timeout duro y límite de CPU.
  - Las tools NO corren adentro: el código llama a proxies que piden la
    ejecución al harness por un canal JSON. Las credenciales y la política
    (Módulo 5) se quedan del lado del harness.
  - Allowlist de tools, tope de llamadas y tope de tamaño de salida.

⚠ Un subproceso NO es una frontera de seguridad. En producción usá un
contenedor o microVM efímero sin red (gVisor, Firecracker), la tool de code
execution de la API, o un entorno gestionado (Managed Agents). La interfaz
(`Sandbox.run(code) → SandboxResult`) es la misma: cambia el adaptador.

Uso:
    python code_execution.py                    # comparación determinista, sin API key
    ANTHROPIC_API_KEY=... python code_execution.py   # + Claude escribiendo el programa
"""

from __future__ import annotations

import json
import os
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MODEL = os.environ.get("AGENT_MODEL", "claude-opus-5-5")

ToolFn = Callable[..., Any]

# ---------------------------------------------------------------------------
# Código que corre DENTRO del sandbox. Habla con el harness por stdin/stdout
# (líneas JSON); los print() del código del modelo se capturan aparte.
# ---------------------------------------------------------------------------

RUNNER = r'''
import io, json, sys, traceback

try:  # límite de CPU aplicado por el propio proceso (POSIX); argv[1] = segundos
    import resource
    _cpu = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_CPU, (_cpu, _cpu))
except (ImportError, IndexError, ValueError, OSError):
    pass

_proto_out = sys.stdout
_proto_in = sys.stdin
_captured = io.StringIO()

class ToolError(Exception):
    pass

def _call(name, kwargs):
    _proto_out.write(json.dumps({"type": "call", "name": name, "args": kwargs}) + "\n")
    _proto_out.flush()
    reply = json.loads(_proto_in.readline())
    if not reply["ok"]:
        raise ToolError(reply["error"])
    return reply["result"]

class _Proxy:
    def __init__(self, prefix=""):
        self._prefix = prefix
    def __getattr__(self, attr):
        if attr.startswith("_"):
            raise AttributeError(attr)
        return _Proxy(f"{self._prefix}.{attr}" if self._prefix else attr)
    def __call__(self, **kwargs):
        return _call(self._prefix, kwargs)

code = json.loads(_proto_in.readline())["code"]
scope = {"tools": _Proxy(), "ToolError": ToolError, "__name__": "__sandbox__"}
sys.stdout = _captured
try:
    exec(compile(code, "<agent>", "exec"), scope)
    msg = {"type": "done", "result": scope.get("result"), "stdout": _captured.getvalue()}
    try:
        line = json.dumps(msg)
    except (TypeError, ValueError):
        msg["result"] = repr(msg["result"])
        line = json.dumps(msg)
except BaseException as exc:
    tb = traceback.format_exception_only(type(exc), exc)[-1].strip()
    line = json.dumps({"type": "error", "error": tb, "stdout": _captured.getvalue()})
_proto_out.write(line + "\n")
_proto_out.flush()
'''


@dataclass
class SandboxResult:
    ok: bool
    result: Any = None
    error: str = ""
    stdout: str = ""
    tool_calls: list[str] = field(default_factory=list)
    duration_s: float = 0.0

    def for_model(self, max_chars: int = 8000) -> str:
        """Lo único que vuelve al contexto del modelo."""
        payload = {"ok": self.ok, "tool_calls": len(self.tool_calls)}
        if self.ok:
            payload["result"] = self.result
        else:
            payload["error"] = self.error
        if self.stdout:
            payload["stdout"] = self.stdout
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > max_chars:
            return text[:max_chars] + f"... [truncado: {len(text)} caracteres; devolvé un resumen en `result`]"
        return text


class Sandbox:
    def __init__(self, tools: dict[str, ToolFn], timeout_s: float = 10.0,
                 max_tool_calls: int = 5000) -> None:
        self.tools = tools                     # allowlist: lo que no está, no existe
        self.timeout_s = timeout_s
        self.max_tool_calls = max_tool_calls

    def run(self, code: str) -> SandboxResult:
        start = time.monotonic()
        calls: list[str] = []
        with tempfile.TemporaryDirectory(prefix="agent-sandbox-") as workdir:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", RUNNER, str(int(self.timeout_s) + 1)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=workdir, env={"PATH": "/usr/bin:/bin"}, text=True,
            )
            lines: queue.Queue[str | None] = queue.Queue()
            reader = threading.Thread(target=self._pump, args=(proc, lines), daemon=True)
            reader.start()
            try:
                self._send(proc, {"code": code})
                return self._serve(proc, lines, calls, start)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

    @staticmethod
    def _pump(proc: subprocess.Popen, lines: queue.Queue) -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    @staticmethod
    def _send(proc: subprocess.Popen, msg: dict) -> None:
        proc.stdin.write(json.dumps(msg, default=str) + "\n")
        proc.stdin.flush()

    def _serve(self, proc, lines, calls, start) -> SandboxResult:
        deadline = start + self.timeout_s
        while True:
            remaining = deadline - time.monotonic()
            try:
                line = lines.get(timeout=max(remaining, 0.001))
            except queue.Empty:
                return SandboxResult(False, error=f"timeout: superó {self.timeout_s}s",
                                     tool_calls=calls, duration_s=time.monotonic() - start)
            if line is None:
                return SandboxResult(False, error="el sandbox terminó sin resultado",
                                     tool_calls=calls, duration_s=time.monotonic() - start)
            msg = json.loads(line)
            if msg["type"] == "call":
                self._send(proc, self._dispatch(msg["name"], msg.get("args", {}), calls))
                continue
            elapsed = time.monotonic() - start
            if msg["type"] == "done":
                return SandboxResult(True, msg["result"], stdout=msg["stdout"],
                                     tool_calls=calls, duration_s=elapsed)
            return SandboxResult(False, error=msg["error"], stdout=msg["stdout"],
                                 tool_calls=calls, duration_s=elapsed)

    def _dispatch(self, name: str, args: dict, calls: list[str]) -> dict:
        """Del lado del harness: acá iría guarded_tool_call (Módulo 5)."""
        if name not in self.tools:
            return {"ok": False, "error": f"tool no permitida: {name}"}
        if len(calls) >= self.max_tool_calls:
            return {"ok": False, "error": f"límite de {self.max_tool_calls} llamadas alcanzado"}
        calls.append(name)
        try:
            return {"ok": True, "result": self.tools[name](**args)}
        except Exception as exc:  # noqa: BLE001 — el error vuelve al código del modelo
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# Costo: loop clásico vs code execution
# ---------------------------------------------------------------------------

def tokens(obj: Any) -> int:
    """~4 caracteres por token. Para cifras exactas: client.messages.count_tokens."""
    return len(json.dumps(obj, ensure_ascii=False, default=str)) // 4


@dataclass(frozen=True)
class LoopCost:
    round_trips: int
    input_tokens: int


def classic_loop_cost(result_tokens: list[int], base_tokens: int = 1500,
                      call_tokens: int = 40) -> LoopCost:
    """Cada tool call es un turno del modelo, y cada turno reenvía TODO el
    historial: el costo de input crece de forma cuadrática con las llamadas."""
    total, history = 0, base_tokens
    for size in result_tokens:
        total += history
        history += call_tokens + size
    total += history  # turno final para responder
    return LoopCost(len(result_tokens) + 1, total)


def code_mode_cost(code: str, result: Any, base_tokens: int = 1500) -> LoopCost:
    """Un turno escribe el código, otro lee el resultado y responde."""
    first = base_tokens
    second = base_tokens + tokens(code) + tokens(result)
    return LoopCost(2, first + second)


# ---------------------------------------------------------------------------
# Agente: el modelo recibe run_code y la API de las tools disponibles
# ---------------------------------------------------------------------------

TOOLS_API = """Dentro del código, `tools` expone (llamadas con argumentos por nombre):
  tools.crm.search_customers(status: "active"|"churned") -> list[{id, name, segment}]
  tools.billing.list_invoices(customer_id: str) -> list[{id, status, usd}]
  tools.support.open_tickets(customer_id: str) -> int
Si una tool falla, lanza ToolError. Asigná la respuesta final a la variable `result`
(JSON serializable y CHICA: agregados, top-N, conteos; no listas enteras)."""

RUN_CODE_TOOL = {
    "name": "run_code",
    "description": "Ejecuta un programa Python en un sandbox aislado sin red ni archivos del usuario. "
                   "Usalo cuando la tarea requiere muchas llamadas a tools, loops o agregaciones. "
                   + TOOLS_API,
    "input_schema": {
        "type": "object",
        "properties": {"code": {"type": "string", "description": "Código Python"}},
        "required": ["code"],
        "additionalProperties": False,
    },
}

SYSTEM = ("Resolvés tareas de datos sobre sistemas internos. Si la tarea implica más de un "
          "puñado de llamadas, escribí un programa con run_code en vez de razonar registro por "
          "registro. Respondé en español, breve, con los números que devolvió el programa.")


def run_agent(client: Any, sandbox: Sandbox, task: str, model: str = MODEL,
              max_turns: int = 6, log: Callable[[str], None] = print) -> str:
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    for _ in range(max_turns):
        response = client.messages.create(model=model, max_tokens=16000, system=SYSTEM,
                                          tools=[RUN_CODE_TOOL], messages=messages)
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return "".join(b.text for b in response.content if b.type == "text")
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            if block.name != "run_code":
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                "content": f"tool desconocida: {block.name}"})
                continue
            run = sandbox.run(str(block.input.get("code", "")))
            log(f"  → run_code: {len(run.tool_calls)} llamadas a tools en {run.duration_s:.2f}s"
                f"{'' if run.ok else '  ✗ ' + run.error}")
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": run.for_model(), "is_error": not run.ok})
        messages.append({"role": "user", "content": results})
    return "[detenido: se alcanzó max_turns]"


# ---------------------------------------------------------------------------
# Datos de demo (deterministas, sin red)
# ---------------------------------------------------------------------------

def build_demo_tools(n_customers: int = 500, seed: int = 7) -> dict[str, ToolFn]:
    rng = random.Random(seed)
    segments = ["smb", "mid", "enterprise"]
    customers = [{"id": f"c{i:03d}", "name": f"Cliente {i:03d}", "segment": rng.choice(segments),
                  "status": "active" if rng.random() < 0.8 else "churned"} for i in range(n_customers)]
    invoices = {
        c["id"]: [{"id": f"{c['id']}-i{j}", "usd": round(rng.uniform(50, 5000), 2),
                   "status": rng.choices(["paid", "overdue"], [0.85, 0.15])[0]}
                  for j in range(rng.randint(1, 6))]
        for c in customers
    }
    tickets = {c["id"]: rng.choice([0, 0, 0, 1, 2, 5]) for c in customers}

    def search_customers(status: str) -> list[dict]:
        if status not in ("active", "churned"):
            raise ValueError(f"status inválido: {status}")
        return [{k: c[k] for k in ("id", "name", "segment")} for c in customers if c["status"] == status]

    def list_invoices(customer_id: str) -> list[dict]:
        return invoices[customer_id]

    def open_tickets(customer_id: str) -> int:
        return tickets[customer_id]

    return {
        "crm.search_customers": search_customers,
        "billing.list_invoices": list_invoices,
        "support.open_tickets": open_tickets,
    }


# El programa que escribiría el modelo para la tarea del demo
DEMO_PROGRAM = """
customers = tools.crm.search_customers(status="active")
at_risk = []
for c in customers:
    overdue = [i for i in tools.billing.list_invoices(customer_id=c["id"]) if i["status"] == "overdue"]
    if not overdue:
        continue
    tickets = tools.support.open_tickets(customer_id=c["id"])
    if tickets >= 2:
        at_risk.append({"customer": c["name"], "segment": c["segment"],
                        "overdue_usd": round(sum(i["usd"] for i in overdue), 2), "tickets": tickets})
at_risk.sort(key=lambda r: -r["overdue_usd"])
by_segment = {}
for r in at_risk:
    by_segment[r["segment"]] = by_segment.get(r["segment"], 0) + 1
print(f"revisados {len(customers)} clientes activos")
result = {"at_risk": len(at_risk), "by_segment": by_segment, "top5": at_risk[:5]}
"""

DEMO_TASK = ("¿Qué clientes activos tienen facturas vencidas y 2 o más tickets abiertos? "
             "Dame cuántos son, por segmento, y el top 5 por monto vencido.")


def main() -> None:
    tools = build_demo_tools()
    sandbox = Sandbox(tools)

    print("=== Code execution: el programa corre en el sandbox ===")
    run = sandbox.run(DEMO_PROGRAM)
    print(f"  ok={run.ok}  llamadas a tools={len(run.tool_calls)}  duración={run.duration_s:.2f}s")
    print(f"  stdout: {run.stdout.strip()}")
    print(f"  al modelo vuelve: {run.for_model()[:160]}...\n")

    # Para estimar el loop clásico, medimos el tamaño real de cada resultado
    sizes = [tokens(tools["crm.search_customers"](status="active"))]
    for c in tools["crm.search_customers"](status="active"):
        sizes.append(tokens(tools["billing.list_invoices"](customer_id=c["id"])))
    sizes += [tokens(0)] * (len(run.tool_calls) - len(sizes))
    classic, code = classic_loop_cost(sizes), code_mode_cost(DEMO_PROGRAM, run.result)
    print("=== Costo estimado de la misma tarea ===")
    print(f"  loop clásico:    {classic.round_trips:>5} round trips · ~{classic.input_tokens:>12,} tokens de input")
    print(f"  code execution:  {code.round_trips:>5} round trips · ~{code.input_tokens:>12,} tokens de input\n")

    print("=== Límites del sandbox ===")
    os.environ.setdefault("BILLING_API_TOKEN", "tok-demo-del-harness")  # vive en el harness
    for label, program in (
        ("tool fuera de la allowlist", "result = tools.payments.refund(customer_id='c001')"),
        ("bucle infinito", "while True:\n    pass"),
        ("leer el token del harness", "import os\nresult = os.environ.get('BILLING_API_TOKEN')"),
        ("error en el código", "result = 1 / 0"),
    ):
        r = Sandbox(tools, timeout_s=2).run(program)
        print(f"  {label:28} → {r.result if r.ok else r.error}")
    print()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("(Sin ANTHROPIC_API_KEY: se omite la parte con Claude)")
        return

    import anthropic

    print(f"=== Tarea con Claude: {DEMO_TASK}")
    print(run_agent(anthropic.Anthropic(), sandbox, DEMO_TASK))


if __name__ == "__main__":
    main()
