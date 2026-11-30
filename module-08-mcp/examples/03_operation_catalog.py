"""
Módulo 8 — Ejemplo 3: Catálogo de operaciones con descubrimiento progresivo

Problema: un agente conectado a GitHub, Jira, AWS, billing, CRM... expone
cientos o miles de tools. Mandar todos los schemas en cada request:
  - cuesta tokens (y caché) en cada turno,
  - empeora la elección de tool (más opciones parecidas = más errores).

Solución (harness): el modelo NO ve las tools. Ve 4 meta-tools y descubre
lo que necesita bajo demanda:

    list_capabilities()                  → ¿a qué sistemas estoy conectado?
    search_operations(query, capability?) → candidatos (id + 1 línea, sin schema)
    load_operation(id)                   → schema (tool) o instrucciones (skill)
    execute_operation(id, args)          → ejecuta, validando contra el schema

Vocabulario:
    Capability → agrupa tools; unidad que conectás, autenticás y a la que aplicás política (aws, jira)
    Tool       → acción atómica con schema
    Composite  → tool cuya composición está escrita en código (determinista, 1 llamada)
    Skill      → composición escrita como instrucciones; referencia tools por id
    Operation  → lo que el agente busca y ejecuta: cualquiera de las tres anteriores

Regla: los schemas viven en UN solo lugar (la definición de la tool). La
skill solo referencia ids; al cargarla, el harness resuelve esos schemas.

Todo el catálogo es Python puro y testeable sin red. Solo `run_agent` usa
Claude, y recibe el cliente por parámetro.

Uso:
    export ANTHROPIC_API_KEY="sk-ant-..."
    python 03_operation_catalog.py
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MODEL = os.environ.get("CATALOG_MODEL", "claude-opus-5-5")

Handler = Callable[[dict[str, Any]], Any]

_TOKEN_RE = re.compile(r"[a-záéíóúñü0-9]+", re.IGNORECASE)
_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def tokenize(text: str) -> list[str]:
    """Separa también snake_case y puntos: 'billing.list_invoices' → billing, list, invoices."""
    return [t.lower() for t in _TOKEN_RE.findall(text.replace("_", " "))]


# ---------------------------------------------------------------------------
# Modelo del catálogo
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    id: str
    capability: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    composite: bool = False

    @property
    def kind(self) -> str:
        return "composite" if self.composite else "tool"


@dataclass(frozen=True)
class Skill:
    id: str
    capability: str
    description: str
    instructions: str
    tool_refs: tuple[str, ...]
    kind: str = field(default="skill", init=False)


Operation = Tool | Skill


class CatalogError(ValueError):
    """Error de configuración del catálogo (no del agente)."""


class OperationCatalog:
    def __init__(self) -> None:
        self._capabilities: dict[str, str] = {}
        self._ops: dict[str, Operation] = {}
        self._loaded: set[str] = set()

    # -- registro ----------------------------------------------------------

    def add_capability(self, name: str, description: str) -> None:
        self._capabilities[name] = description

    def register(self, op: Operation) -> None:
        if op.capability not in self._capabilities:
            raise CatalogError(f"capability desconocida: {op.capability}")
        if op.id in self._ops:
            raise CatalogError(f"operación duplicada: {op.id}")
        if isinstance(op, Skill):
            missing = [r for r in op.tool_refs if not isinstance(self._ops.get(r), Tool)]
            if missing:
                raise CatalogError(f"skill {op.id} referencia tools inexistentes: {missing}")
        self._ops[op.id] = op

    def __len__(self) -> int:
        return len(self._ops)

    @property
    def tools(self) -> list[Tool]:
        return [op for op in self._ops.values() if isinstance(op, Tool)]

    # -- primitivas que ve el modelo ---------------------------------------

    def list_capabilities(self) -> list[dict[str, Any]]:
        counts = Counter(op.capability for op in self._ops.values())
        return [
            {"name": name, "description": desc, "operations": counts[name]}
            for name, desc in sorted(self._capabilities.items())
        ]

    def search_operations(
        self, query: str, capability: str | None = None, k: int = 5
    ) -> list[dict[str, str]]:
        """Búsqueda léxica con IDF sobre id + descripción.

        Devuelve solo metadata compacta (sin schema): el modelo elige y
        después carga. En producción, cambiala por BM25/embeddings + rerank
        (Módulo 6); la interfaz no cambia.
        """
        candidates = [
            op for op in self._ops.values() if capability is None or op.capability == capability
        ]
        if not candidates:
            return []
        docs = {op.id: set(tokenize(f"{op.id} {op.description}")) for op in candidates}
        n = len(docs)
        df = Counter(tok for toks in docs.values() for tok in toks)
        q = set(tokenize(query))
        scored = []
        for op in candidates:
            score = sum(math.log(1 + n / df[t]) for t in q & docs[op.id])
            if score > 0:
                scored.append((-score, op.id, op))
        scored.sort()
        return [
            {"id": op.id, "kind": op.kind, "capability": op.capability, "description": op.description}
            for _, _, op in scored[:k]
        ]

    def load_operation(self, op_id: str) -> dict[str, Any]:
        op = self._get(op_id)
        self._loaded.add(op_id)
        if isinstance(op, Tool):
            return {"id": op.id, "kind": op.kind, "input_schema": op.input_schema}
        # Skill: instrucciones + schemas resueltos desde las tools referenciadas
        for ref in op.tool_refs:
            self._loaded.add(ref)
        return {
            "id": op.id,
            "kind": "skill",
            "instructions": op.instructions,
            "tools": [
                {"id": ref, "input_schema": self._ops[ref].input_schema} for ref in op.tool_refs
            ],
        }

    def execute_operation(self, op_id: str, args: dict[str, Any]) -> dict[str, Any]:
        op = self._get(op_id)
        if isinstance(op, Skill):
            raise CatalogError(
                f"{op_id} es una skill: seguí sus instrucciones y ejecutá sus tools"
            )
        if op_id not in self._loaded:
            # Fuerza el camino progresivo: no se ejecuta lo que no se cargó
            raise CatalogError(f"cargá {op_id} con load_operation antes de ejecutarla")
        validate_args(op.input_schema, args)
        return {"ok": True, "result": op.handler(args)}

    def _get(self, op_id: str) -> Operation:
        if op_id not in self._ops:
            raise CatalogError(f"operación desconocida: {op_id}")
        return self._ops[op_id]


def validate_args(schema: dict[str, Any], args: dict[str, Any]) -> None:
    """Validación mínima: requeridos, campos desconocidos y tipos de primer nivel.
    Nunca confíes en que el modelo respetó el schema."""
    if not isinstance(args, dict):
        raise CatalogError("args debe ser un objeto")
    props = schema.get("properties", {})
    missing = [r for r in schema.get("required", []) if r not in args]
    if missing:
        raise CatalogError(f"faltan argumentos requeridos: {missing}")
    unknown = sorted(set(args) - set(props))
    if unknown:
        raise CatalogError(f"argumentos desconocidos: {unknown}")
    for name, value in args.items():
        expected = props[name].get("type")
        types = _JSON_TYPES.get(expected)
        bad_bool = isinstance(value, bool) and expected in ("integer", "number")
        if types and (not isinstance(value, types) or bad_bool):
            raise CatalogError(f"{name} debe ser {expected}")
        if "enum" in props[name] and value not in props[name]["enum"]:
            raise CatalogError(f"{name} debe ser uno de {props[name]['enum']}")


# ---------------------------------------------------------------------------
# Interfaz hacia el modelo: 4 meta-tools en vez de N tools
# ---------------------------------------------------------------------------

META_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_capabilities",
        "description": "Lista los sistemas conectados (capabilities) y cuántas operaciones tiene cada uno. "
        "Usala si el usuario pregunta qué podés hacer o si no sabés qué sistema aplica.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "search_operations",
        "description": "Busca operaciones (tools, composites o skills) por intención. Devuelve id, tipo, "
        "capability y una línea de descripción, sin schema. Filtrá por capability si ya sabés cuál.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Intención en lenguaje natural"},
                "capability": {"type": "string", "description": "Opcional: aws, jira, ..."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "load_operation",
        "description": "Carga una operación por id: devuelve el input_schema (tool/composite) o las "
        "instrucciones y schemas de sus tools (skill). Obligatorio antes de ejecutar.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "execute_operation",
        "description": "Ejecuta una tool o composite ya cargada, con args que respeten su input_schema.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "args": {"type": "object"}},
            "required": ["id", "args"],
            "additionalProperties": False,
        },
    },
]

SYSTEM = """Tenés acceso a sistemas externos a través de un catálogo de operaciones.
No conocés las operaciones de antemano: buscalas con search_operations, cargá la elegida
con load_operation y ejecutala con execute_operation.
- Preferí una composite tool sobre armar la composición a mano.
- Si una skill aplica, seguí sus instrucciones al pie de la letra.
- Si dos capabilities distintas sirven para lo mismo (p. ej. jira y linear) y el usuario
  no dijo cuál, no adivines: preguntale cuál usar."""


def dispatch(catalog: OperationCatalog, name: str, tool_input: dict[str, Any]) -> tuple[str, bool]:
    """Ejecuta una meta-tool. Devuelve (contenido JSON, is_error).

    Los errores vuelven al modelo como tool_result con is_error=True para
    que pueda replanificar (Módulo 5): nunca rompen el loop.
    """
    try:
        if name == "list_capabilities":
            out: Any = catalog.list_capabilities()
        elif name == "search_operations":
            out = catalog.search_operations(tool_input["query"], tool_input.get("capability"))
        elif name == "load_operation":
            out = catalog.load_operation(tool_input["id"])
        elif name == "execute_operation":
            out = catalog.execute_operation(tool_input["id"], tool_input.get("args", {}))
        else:
            raise CatalogError(f"meta-tool desconocida: {name}")
        return json.dumps(out, ensure_ascii=False, default=str), False
    except CatalogError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False), True
    except Exception as exc:  # noqa: BLE001 — fallo del handler: se informa al modelo, no se propaga
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), True


def estimate_tokens(obj: Any) -> int:
    """Aproximación grosera (~4 caracteres por token) para comparar órdenes de magnitud.
    Para cifras exactas usá client.messages.count_tokens."""
    return len(json.dumps(obj, ensure_ascii=False)) // 4


def context_cost(catalog: OperationCatalog) -> dict[str, int]:
    all_tools = [
        {"name": t.id, "description": t.description, "input_schema": t.input_schema}
        for t in catalog.tools
    ]
    return {
        "tools_in_catalog": len(all_tools),
        "all_schemas_tokens": estimate_tokens(all_tools),
        "meta_tools_tokens": estimate_tokens(META_TOOLS),
    }


# ---------------------------------------------------------------------------
# Loop del agente (cliente inyectado → testeable con un fake)
# ---------------------------------------------------------------------------

def run_agent(
    client: Any,
    catalog: OperationCatalog,
    task: str,
    model: str = MODEL,
    max_turns: int = 12,
    log: Callable[[str], None] = print,
) -> str:
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    for _ in range(max_turns):
        response = client.messages.create(
            model=model, max_tokens=16000, system=SYSTEM, tools=META_TOOLS, messages=messages
        )
        # Devolver el content completo (incluye bloques de thinking) sin modificar
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            return "".join(b.text for b in response.content if b.type == "text")
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            content, is_error = dispatch(catalog, block.name, block.input)
            log(f"  → {block.name}({json.dumps(block.input, ensure_ascii=False)})"
                f"{'  ✗' if is_error else ''}")
            results.append(
                {"type": "tool_result", "tool_use_id": block.id, "content": content, "is_error": is_error}
            )
        messages.append({"role": "user", "content": results})  # todos los resultados juntos
    return "[detenido: se alcanzó max_turns]"


# ---------------------------------------------------------------------------
# Catálogo de demo (datos falsos, sin red)
# ---------------------------------------------------------------------------

_COSTS = [
    {"service": "lambda", "team": "payments", "usd": 412.5},
    {"service": "s3", "team": "payments", "usd": 120.0},
    {"service": "rds", "team": "platform", "usd": 980.0},
    {"service": "lambda", "team": "platform", "usd": 88.0},
]


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [],
            "additionalProperties": False}


def _cost_by_team(args: dict[str, Any]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in _COSTS:
        totals[row["team"]] = totals.get(row["team"], 0.0) + row["usd"]
    return dict(sorted(totals.items()))


def build_demo_catalog(filler_per_capability: int = 0) -> OperationCatalog:
    """`filler_per_capability` agrega tools de relleno para simular escala real."""
    c = OperationCatalog()
    for name, desc in {
        "aws": "Cuenta AWS de producción (solo lectura)",
        "billing": "Facturación de clientes",
        "crm": "CRM de clientes",
        "jira": "Gestión de tareas del equipo de plataforma",
        "linear": "Gestión de tareas del equipo de producto",
    }.items():
        c.add_capability(name, desc)

    month = {"month": {"type": "string", "description": "YYYY-MM"}}
    c.register(Tool("aws.list_services", "aws", "Lista los servicios AWS que usamos",
                    _obj({}), lambda a: sorted({r["service"] for r in _COSTS})))
    c.register(Tool("aws.get_cost_and_usage", "aws",
                    "Costos cloud AWS del mes por servicio y equipo (filas crudas)",
                    _obj(month, ["month"]), lambda a: _COSTS))
    c.register(Tool("aws.monthly_cloud_cost_by_team", "aws",
                    "Composite: costo cloud mensual total agregado por equipo, formato estándar",
                    _obj(month, ["month"]), _cost_by_team, composite=True))
    c.register(Tool("crm.search_customers", "crm", "Busca clientes por estado",
                    _obj({"status": {"type": "string", "enum": ["active", "churned"]}}, ["status"]),
                    lambda a: [{"id": "c1", "name": "Acme"}, {"id": "c2", "name": "Globex"}]))
    c.register(Tool("billing.list_invoices", "billing", "Lista facturas de un cliente",
                    _obj({"customer_id": {"type": "string"}}, ["customer_id"]),
                    lambda a: [{"id": "i1", "status": "overdue" if a["customer_id"] == "c1" else "paid"}]))
    task = _obj({"title": {"type": "string"}}, ["title"])
    c.register(Tool("jira.create_issue", "jira", "Crea una tarea de seguimiento en Jira",
                    task, lambda a: {"key": "PLAT-101", "title": a["title"]}))
    c.register(Tool("linear.create_issue", "linear", "Crea una tarea de seguimiento en Linear",
                    task, lambda a: {"id": "PRD-7", "title": a["title"]}))
    c.register(Skill(
        "skill.overdue_invoices_report", "billing",
        "Reporte de clientes activos con facturas vencidas",
        "1. crm.search_customers con status=active. 2. Para cada cliente, "
        "billing.list_invoices. 3. Quedate con las facturas status=overdue. "
        "4. Respondé una tabla markdown: cliente | facturas vencidas.",
        ("crm.search_customers", "billing.list_invoices"),
    ))

    for cap in ("aws", "billing", "crm", "jira", "linear"):
        for i in range(filler_per_capability):
            c.register(Tool(
                f"{cap}.admin_op_{i}", cap, f"Operación administrativa {i} de {cap}",
                _obj({"resource_id": {"type": "string"}, "dry_run": {"type": "boolean"}},
                     ["resource_id"]),
                lambda a: {"ok": True},
            ))
    return c


def main() -> None:
    catalog = build_demo_catalog(filler_per_capability=40)
    cost = context_cost(catalog)
    print("=== Costo de contexto por request ===")
    print(f"  Todas las tools ({cost['tools_in_catalog']}): ~{cost['all_schemas_tokens']} tokens")
    print(f"  4 meta-tools:          ~{cost['meta_tools_tokens']} tokens\n")

    print("=== Búsqueda sin LLM ===")
    for q in ("costo cloud mensual por equipo", "crear tarea de seguimiento"):
        hits = catalog.search_operations(q, k=3)
        print(f"  {q!r} → {[h['id'] for h in hits]}")
    print()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("(Sin ANTHROPIC_API_KEY: se omite la parte con Claude)")
        return

    import anthropic

    client = anthropic.Anthropic()
    for task in (
        "¿Cuánto gastamos en cloud este mes (2026-11) por equipo?",
        "Armá el reporte de clientes activos con facturas vencidas.",
        "Creá una tarea de seguimiento: revisar costos de RDS.",
    ):
        print(f"=== Tarea: {task}")
        print(run_agent(client, catalog, task), "\n")


if __name__ == "__main__":
    main()
