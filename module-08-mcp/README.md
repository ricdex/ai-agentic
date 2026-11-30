# Módulo 8 — MCP (Model Context Protocol)

> "MCP es al AI lo que HTTP fue a la web: el protocolo que permite que cualquier herramienta hable con cualquier modelo."

---

## Paso a paso

1. Ejecutá `examples/01_mcp_server.py` y listá una sola herramienta local.
2. Ejecutá `02_mcp_client.py` para comprobar descubrimiento, llamada y resultado de esa herramienta.
3. Documentá qué puede hacer, qué no puede hacer y con qué identidad se ejecuta.
4. Añadí una integración externa solo después de imponer permisos mínimos, validación de input y trazas.
5. Cuando las tools pasen de unas decenas, ejecutá `03_operation_catalog.py` y compará el costo de contexto de mandar todas las tools contra el de 4 meta-tools de descubrimiento (sección 8.7).

**Complejidad a evitar:** instalar servidores MCP por moda o exponer filesystem, secretos y producción a un mismo agente.

---

## 8.1 Qué es MCP y por qué importa

MCP (Model Context Protocol) es un protocolo open-source de Anthropic que estandariza cómo los modelos de lenguaje se conectan a herramientas y fuentes de datos externas.

**Antes de MCP:**
```
Claude ──→ tool_use hardcodeado en tu código
GPT    ──→ function calling hardcodeado en tu código
Gemini ──→ function calling hardcodeado en tu código
```
Cada integración era ad-hoc. Cambiar de modelo = reescribir todas las herramientas.

**Con MCP:**
```
[Claude] ─┐
[GPT]    ─┼──→ MCP Client ──→ MCP Server ──→ [GitHub, Jira, DB, filesystem, ...]
[Cursor] ─┘
```
Una herramienta implementada como MCP server funciona con cualquier cliente MCP.

---

## 8.2 Arquitectura MCP

```
┌─────────────────────────────────────────────────────────┐
│                     HOST (tu app)                       │
│                                                         │
│  ┌─────────────┐    ┌──────────────────────────────┐   │
│  │   Claude    │    │        MCP Client             │   │
│  │   (o GPT,   │◄───┤                               │   │
│  │    etc.)    │    │  - Descubre las herramientas  │   │
│  └─────────────┘    │  - Llama tools del servidor  │   │
│                     │  - Gestiona la conexión       │   │
│                     └───────────┬──────────────────┘   │
└─────────────────────────────────┼───────────────────────┘
                                  │ JSON-RPC 2.0
                          ┌───────▼──────────────────┐
                          │      MCP Server          │
                          │                          │
                          │  tools:                  │
                          │   - list_issues()        │
                          │   - create_pr()          │
                          │   - search_code()        │
                          │  resources:              │
                          │   - repo_content         │
                          │  prompts:                │
                          │   - code_review_template │
                          └──────────────────────────┘
```

**Tres primitivas MCP:**
- **Tools**: funciones que el modelo puede llamar (equivalente a tool_use)
- **Resources**: datos que el modelo puede leer (archivos, DB, APIs)
- **Prompts**: templates de prompts parametrizables

---

## 8.3 Cómo funciona el protocolo

MCP usa JSON-RPC 2.0 sobre:
- **stdio**: el host lanza el servidor como subprocess y comunica por stdin/stdout
- **HTTP + SSE**: para servidores remotos

```
Client → Server: {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
Server → Client: {"jsonrpc": "2.0", "result": {"tools": [...]}, "id": 1}

Client → Server: {"jsonrpc": "2.0", "method": "tools/call",
                  "params": {"name": "search_code", "arguments": {"query": "payment"}}, "id": 2}
Server → Client: {"jsonrpc": "2.0", "result": {"content": [{"type": "text", "text": "..."}]}, "id": 2}
```

---

## 8.4 MCP servers que ya existen

Podés usar MCP servers ya construidos en lugar de implementar herramientas desde cero:

```bash
# Instalar MCP SDK
pip install mcp

# Servidores oficiales disponibles
# Ver: https://github.com/modelcontextprotocol/servers
```

| Servidor | Qué hace |
|----------|---------|
| `mcp-server-github` | Issues, PRs, repos, code search |
| `mcp-server-postgres` | Queries SQL a PostgreSQL |
| `mcp-server-filesystem` | Leer/escribir archivos de forma segura |
| `mcp-server-brave-search` | Web search |
| `mcp-server-slack` | Mensajes, canales, usuarios |

---

## 8.5 Cuándo construir vs usar un server existente

**Usá un server existente si:**
- El servidor oficial cubre tu caso de uso
- Querés integrar Claude Code, Cursor o Windsurf con una herramienta estándar

**Construí tu propio server si:**
- Tenés APIs internas que no tienen server oficial
- Necesitás lógica de negocio específica en la capa de herramientas
- Querés exponer capacidades de tu sistema a múltiples clientes AI

---

## 8.6 MCP en Claude Code

Claude Code usa MCP nativo. Podés agregar servidores en `~/.claude/settings.json`:

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_..."}
    },
    "mi-sistema-interno": {
      "command": "python",
      "args": ["/ruta/a/mi_mcp_server.py"]
    }
  }
}
```

Una vez configurado, Claude Code puede usar las herramientas del servidor directamente, sin que vos definas nada extra.

---

## 8.7 Cuando tenés 1.000 tools: operaciones y descubrimiento progresivo

Conectá un agente a GitHub, Jira, Slack, AWS, Stripe, Datadog y una docena de sistemas internos y en seguida tenés **cientos de MCP servers con 20-30 tools cada uno**. La solución ingenua es mandarle al modelo todos los schemas en cada request. Funciona técnicamente, pero es la abstracción equivocada:

- **Costo:** miles de schemas se pagan en cada turno (y cualquier cambio en la lista invalida la caché).
- **Precisión:** con 40 tools parecidas (`create_issue` en Jira, en Linear y en GitHub), el modelo elige peor.
- **Acoplamiento:** el prompt crece con cada integración nueva.

MCP es el **transporte y el contrato**. Cómo se descubren, componen, autorizan y ejecutan las operaciones lo decide **el harness**.

### El vocabulario

| Concepto | Qué es | Ejemplo |
|---|---|---|
| **Capability** | Agrupa tools. Es lo que conectás, autenticás y a lo que le aplicás política | `aws`, `jira`, `billing` |
| **Tool** | Acción atómica con schema | `billing.list_invoices(customer_id)` |
| **Composite tool** | Composición **escrita en código**: 1 llamada, resultado determinista, la política ve una sola acción | `aws.monthly_cloud_cost_by_team(month)` |
| **Skill** | Composición **escrita como instrucciones**: el modelo la sigue llamando tools | "1. buscar clientes activos 2. listar sus facturas 3. filtrar vencidas" |
| **Operation** | Lo que el agente **busca y ejecuta**: cualquiera de las tres anteriores | — |

El agente piensa en **operaciones** (unidades de intención como "calcular el costo cloud del mes por equipo"), no en comandos ni en clicks. Una operación suele **nacer como skill** y, cuando se estabiliza y se vuelve crítica, se "compila" en una composite tool.

Dos reglas que evitan el desorden:
1. **Los schemas viven en un solo lugar**: la definición de la tool. Una skill referencia tools por id; al cargarla, el harness resuelve esos schemas.
2. **El camino simple sigue siendo simple**: "¿qué servicios AWS usamos?" es buscar → cargar → llamar una tool. Llamar una tool directamente, sin skill, es un camino de primera clase, no una excepción.

### La interfaz que ve el modelo

En vez de N tools, el modelo recibe **4 meta-tools**:

```
list_capabilities()                      → ¿a qué sistemas estoy conectado?
search_operations(query, capability?)    → candidatos: id + kind + 1 línea (sin schema)
load_operation(id)                       → schema (tool) o instrucciones + schemas (skill)
execute_operation(id, args)              → valida contra el schema y ejecuta
```

```
"¿Cuánto gastamos en cloud por equipo?"
   │
   ├─ search_operations("costo cloud por equipo")
   │     → aws.monthly_cloud_cost_by_team (composite), aws.get_cost_and_usage (tool)
   ├─ load_operation("aws.monthly_cloud_cost_by_team")   → input_schema {month}
   └─ execute_operation(..., {"month": "2026-11"})       → {payments: 532.5, platform: 1068.0}
```

`list_capabilities()` resuelve dos problemas reales: el usuario no sabe a qué está conectado el agente ("¿qué podés hacer?"), y cuando **dos sistemas sirven para lo mismo** (Jira y Linear para "crear una tarea") el agente ve la ambigüedad en los resultados de búsqueda y **pregunta** en vez de adivinar.

El harness, no el modelo, impone las reglas: no se ejecuta lo que no se cargó, los argumentos se validan contra el schema, una skill no se "ejecuta" (se siguen sus instrucciones) y cualquier error vuelve como `tool_result` con `is_error` para que el agente replanifique.

### Cuándo NO hacer esto

Si tu agente tiene **5-20 tools estables**, dáselas directamente: es el diseño correcto. El descubrimiento progresivo agrega un par de turnos por tarea; se paga solo cuando el catálogo es grande o cambia seguido. Mismo criterio que para skills ([Módulo 2, sección 2.8](../module-02-workflow-design/README.md#28-skills-instrucciones-que-se-cargan-bajo-demanda)): unas decenas de skills pueden ir con nombre y descripción en el system prompt, pero miles de tools que cambian constantemente van detrás de una búsqueda.

### Alternativa gestionada: tool search de la API

Si no necesitás skills ni composites en el mismo catálogo, la API de Claude trae una **tool search** nativa: marcás las tools con `defer_loading: true` y agregás `tool_search_tool_bm25_20251119` (o la variante regex). Claude busca y carga solo los schemas relevantes, y como los agrega en vez de reemplazarlos, **no rompe la caché**. Regla: nunca marques *todas* las tools como diferidas (la API devuelve 400).

```python
tools = [
    {"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"},
    {"name": "billing_list_invoices", "description": "...", "input_schema": {...},
     "defer_loading": True},
    # ... cientos más con defer_loading
]
```

Usá el catálogo propio cuando quieras un modelo de operaciones unificado (tools + composites + skills), política por capability o tu propio ranking. Usá la tool search nativa cuando solo necesites esconder schemas.

### Cómo medir que funciona

- **Costo de contexto:** tokens por request con todas las tools vs. con meta-tools (el ejemplo lo imprime).
- **Precisión de selección:** % de tareas donde la operación ejecutada es la esperada. Armá un set de pares `(tarea → operación correcta)` y medilo como cualquier eval del [Módulo 10](../module-10-evals/README.md).
- **Llamadas innecesarias:** búsquedas o cargas por tarea. Si crecen, mejorá las descripciones o el ranking (BM25 + embeddings + rerank del [Módulo 6](../module-06-rag-memory/README.md#610-reranking-recuperar-mucho-reordenar-poco)).

---

## Ejemplos con output

El código completo y el output esperado de cada ejemplo están en [EXAMPLES.md](./EXAMPLES.md):

| Ejemplo | Qué demuestra |
|---|---|
| [01 — MCP Server mínimo](./EXAMPLES.md#ejemplo-1--mcp-server-mínimo) | Server con 3 tools; intercambio JSON-RPC real entre cliente y servidor |
| [02 — MCP Client con Claude](./EXAMPLES.md#ejemplo-2--mcp-client-conectar-claude-con-el-servidor) | Claude descubre las tools del server y las usa sin código extra |
| [03 — Configurar en Claude Code](./EXAMPLES.md#ejemplo-3--configurar-el-servidor-en-claude-code) | settings.json para registrar servers de GitHub, Postgres y código propio |
| [04 — Catálogo de operaciones](./EXAMPLES.md#ejemplo-4--catálogo-de-operaciones-con-descubrimiento-progresivo) | 207 tools detrás de 4 meta-tools; composite vs skill; ambigüedad Jira/Linear |

---

## Ejercicio

Construí un MCP server para el proyecto final del curso que exponga:
1. `list_open_issues(repo)` — lista issues abiertos de un repo
2. `get_file_content(repo, path)` — lee un archivo del repo
3. `search_code(repo, query)` — busca texto en el código
4. `create_pr(repo, branch, title, body)` — crea un PR

Luego conectá ese server con Claude Code para que pueda usarlo directamente desde el chat.

**Extensión (sección 8.7):** registrá esas 4 tools en el `OperationCatalog` de `03_operation_catalog.py` bajo la capability `github`, agregá una skill `skill.triage_issue` que combine `list_open_issues` + `get_file_content`, y medí la precisión de selección con 10 tareas escritas por vos.

---

Siguiente: [Módulo 9 → Streaming](../module-09-streaming/README.md)
