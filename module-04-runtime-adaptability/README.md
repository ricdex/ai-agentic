# Módulo 4 — Runtime Adaptability

> "Un agente de producción no es uno que siempre hace lo mismo. Es uno que sabe cuándo ser agresivo, cuándo ser conservador, y cuándo llamar a un humano."

---

## Paso a paso

1. Ejecutá `examples/stage_aware.py` y compará la misma tarea en `dev`, `staging` y `production`.
2. Escribí una política simple: permisos, presupuesto, timeout y condición de escalamiento por entorno.
3. Probá un caso de baja confianza o presupuesto agotado; el resultado esperado es parar o escalar, no insistir.
4. Solo después añadí routing dinámico de modelos o reasoning más costoso.
5. Ejecutá `examples/selection_layer.py`: clasificar, rankear y rutear sin pedirle al modelo grande que escriba nada (§4.6).

**Objetivo al terminar:** cada acción sensible tiene una política explícita, no una instrucción vaga en el prompt.

---

## 4.1 El problema del agente estático

Un agente que siempre opera igual tiene un problema fundamental: el costo de error varía enormemente según el contexto.

**Mismo error, diferente impacto:**

| Contexto | Agente modifica auth.py sin tests | Consecuencia |
|---|---|---|
| Branch local, dev | Falla el build local | Bajo impacto |
| PR en staging | Falla el pipeline | Medio impacto |
| Hotfix en producción | Caída del servicio | Crítico |

El agente necesita **saber en qué contexto está** y **ajustar su comportamiento**.

---

## 4.2 Variables de runtime que importan

```python
@dataclass
class RuntimeContext:
    # Ambiente
    stage: str              # "dev" | "staging" | "production"
    branch: str             # "feature/xyz" | "main" | "hotfix/..."

    # Estado actual
    test_failures: int      # cuántos ciclos fallaron ya
    budget_tokens_used: int # tokens gastados hasta ahora
    budget_tokens_max: int  # presupuesto total
    elapsed_seconds: float  # tiempo transcurrido

    # Riesgo del cambio
    files_touched: list[str]      # qué archivos se modificaron
    is_critical_path: bool        # ¿toca auth, payments, data migration?
    has_schema_changes: bool      # ¿modifica la DB?

    # Historial
    past_failures_this_week: int  # tendencia de fallas recientes
```

---

## 4.3 Decision criteria dinámicos

Con este contexto, el agente puede tomar decisiones distintas:

```python
def should_escalate_to_human(ctx: RuntimeContext) -> tuple[bool, str]:
    # Regla 1: en producción, cualquier toque a archivos críticos requiere humano
    if ctx.stage == "production" and ctx.is_critical_path:
        return True, "Archivo crítico en producción — requiere revisión humana"

    # Regla 2: si ya falló 3 veces, escalar
    if ctx.test_failures >= 3:
        return True, f"3 intentos fallidos — escalar para debugging manual"

    # Regla 3: si hay cambios de schema, siempre humano
    if ctx.has_schema_changes:
        return True, "Cambio de schema de DB — requiere revisión humana"

    # Regla 4: si se acabó el presupuesto
    if ctx.budget_tokens_used >= ctx.budget_tokens_max * 0.9:
        return True, "Presupuesto de tokens casi agotado"

    return False, ""

def get_model_for_context(ctx: RuntimeContext) -> str:
    # Problema complejo o contexto crítico → modelo más capaz
    if ctx.is_critical_path or ctx.stage == "production":
        return "claude-opus-5"

    # Iteración después de fallo → más razonamiento
    if ctx.test_failures > 0:
        return "claude-sonnet-5"

    # Caso estándar
    return "claude-sonnet-5"

def get_agent_temperature_guidance(ctx: RuntimeContext) -> str:
    """Instrucciones que hacen al agente más o menos conservador."""
    if ctx.stage == "production":
        return (
            "Estás en PRODUCCIÓN. Sé extremadamente conservador. "
            "Hacé el cambio mínimo necesario. "
            "Si tenés duda, escalá al humano en lugar de adivinar."
        )
    elif ctx.test_failures > 1:
        return (
            f"Ya fallaste {ctx.test_failures} veces. "
            "Cambiá completamente tu approach. "
            "Analizá el error desde cero antes de escribir código."
        )
    else:
        return "Procedé normalmente. Iterá si es necesario."
```

---

## 4.4 Extended Thinking para decisiones complejas

Cuando el agente necesita razonar profundamente antes de actuar (diagnóstico de un bug difícil, planificación de un refactor grande), Claude tiene **extended thinking**.

```python
response = client.messages.create(
    model="claude-opus-5",
    max_tokens=16000,
    thinking={
        "type": "enabled",
        "budget_tokens": 10000  # tokens para razonamiento interno
    },
    messages=[{
        "role": "user",
        "content": "Este bug lleva 3 iteraciones sin resolver: [contexto complejo]"
    }]
)

# El agente "piensa" antes de responder
# El thinking es visible en response.content si querés auditarlo
for block in response.content:
    if block.type == "thinking":
        print(f"[Razonamiento interno]\n{block.thinking[:500]}...")
    elif block.type == "text":
        print(f"[Respuesta]\n{block.text}")
```

**Cuándo usar extended thinking:**
- Bugs complejos que no cedieron en 2+ iteraciones
- Planificación de refactors con muchas dependencias
- Análisis de seguridad profundo

**Referencia:** [Extended Thinking](https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking)

---

## 4.5 Confidence thresholds

Un agente bien diseñado sabe cuándo no está seguro:

```python
CONFIDENCE_CHECK_TOOL = {
    "name": "report_confidence",
    "description": (
        "Reportá tu nivel de confianza antes de hacer un cambio importante. "
        "Si tu confianza es baja, el sistema escalará a un humano."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "confidence": {
                "type": "number",
                "description": "Confianza de 0.0 a 1.0"
            },
            "reason": {
                "type": "string",
                "description": "Por qué tu confianza es ese nivel"
            },
            "what_would_increase_confidence": {
                "type": "string",
                "description": "Qué información adicional necesitarías para estar más seguro"
            }
        },
        "required": ["confidence", "reason"]
    }
}
```

Si el agente reporta confianza < 0.7 en un contexto crítico, el sistema escala automáticamente.

---

## 4.6 Selección sin generación (y routing de modelos)

Un harness toma decenas de decisiones chicas por tarea: ¿qué namespace de memoria busco? ¿qué capability es relevante? ¿qué operación cargo? ¿cuáles de los 40 candidatos recuperados merecen contexto? ¿esta tarea necesita el modelo grande? Son problemas de **clasificación, ranking y routing**, no de escritura. Que el modelo de frontera *pueda* hacerlos no significa que deba ser el clasificador, router, reranker y juez de relevancia de cada decisión interna.

La pregunta útil no es "¿qué modelo uso?" sino **"¿esto es un problema de generación o de selección acotada?"**

```
candidatos recuperados  →  selección / reranking   →  lo que entra al contexto
operaciones candidatas  →  selección / scoring     →  lo que vale la pena cargar
request entrante        →  clasificación           →  ruta / modelo / política
```

Retrieval responde qué *podría* ser relevante; la capa de selección decide qué *entra*. Esa capa va **antes** del modelo principal y achica el espacio de decisión:

| Opción | Costo / latencia | Cuándo |
|---|---|---|
| Regla determinística (keywords, regex, tabla) | ~0 | El espacio es chico y estable; casos obvios |
| Similitud de embeddings / léxica | bajo | Rankear candidatos contra una query |
| Cross-encoder o clasificador entrenado | bajo, requiere datos | Volumen alto, etiquetas fijas |
| Modelo de decisión o LLM chico con **enum** | medio | Etiquetas definidas en runtime, sin entrenar |
| Modelo de frontera | alto | Solo cuando la decisión requiere razonar |

Patrones que usa `selection_layer.py`:

- **Espacio de respuestas cerrado.** El selector LLM usa structured outputs con `"enum": [etiquetas]`: no puede inventar una categoría, y el harness igual valida que la etiqueta exista.
- **Cascada.** Reglas primero; si se abstienen o su confianza está bajo el umbral, sube al modelo chico; si tampoco, un fallback conservador. Lo barato resuelve lo obvio.
- **Selección bajo presupuesto.** Score mínimo + top-k + tope de tokens. La función de score es el slot intercambiable (léxico, embeddings, reranker); la política queda en el harness.
- **Routing de modelos.** `tarea → clasificación → capacidad requerida → modelo`. Una FAQ con plantilla no necesita LLM; una extracción va a Haiku; código acotado a Sonnet; alto riesgo o razonamiento abierto a Opus. El riesgo siempre gana sobre el atajo barato.
- **Medí cada selector con tus datos.** `evaluate_selector` da accuracy, abstenciones y matriz de confusión sobre un dataset etiquetado. Un modelo especializado que no le gana a tu baseline solo suma latencia.

> **No es un blueprint.** Si tenés 5 tools y un modelo que resuelve todo bien, el routing dinámico es complejidad gratuita. La capa de selección se justifica cuando el volumen, el costo o el tamaño del espacio de candidatos lo piden.

---

## Ejemplos con output

El código completo y el output esperado de cada ejemplo están en [EXAMPLES.md](./EXAMPLES.md):

| Ejemplo | Qué demuestra |
|---|---|
| [01 — Stage-aware agent](./EXAMPLES.md#ejemplo-1--stage-aware-agent-mismo-agente-comportamiento-diferente) | Dev → Haiku libre; producción + crítico → escala; 3 fallos → cambia approach |
| [02 — Extended thinking](./EXAMPLES.md#ejemplo-2--extended-thinking-para-bugs-complejos) | Race condition resuelta con thinking de 47 líneas donde 2 fixes anteriores fallaron |
| [03 — Confidence threshold](./EXAMPLES.md#ejemplo-3--confidence-threshold-el-agente-sabe-cuándo-no-sabe) | Confianza 95% → procede; confianza 25% + crítico → escala con razón específica |
| [04 — Capa de selección](./EXAMPLES.md#ejemplo-4--capa-de-selección-clasificar-rankear-y-rutear-sin-generar) | Reglas 80% con 2 abstenciones → cascada; 40 memorias → 2 entran (34 de 584 tokens); FAQ sin LLM, pagos en prod a Opus |

---

## Ejercicio

Tomá el `issue_solver.py` del módulo anterior y agregale:

1. **Detección de archivos críticos:** si el issue toca `auth.py`, `payments.py`, o `migrations/`, activar modo conservador
2. **Budget de tokens:** si se gastaron más de X tokens, el agente reporta lo que hizo y espera confirmación
3. **Escalamiento automático:** si falló 3 veces, generar un reporte y "enviar" al humano (imprimir el resumen)

Bonus: agregá un flag `--aggressive` que desactiva las salvaguardas (para branch de dev).

---

Siguiente: [Módulo 5 → Producción y Observabilidad](../module-05-production/README.md)
