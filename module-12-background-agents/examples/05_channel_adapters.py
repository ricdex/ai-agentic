"""
Módulo 12 — Ejemplo 5: El agente no pertenece a Slack — adaptadores de canal

Muchos agentes nacen como un bot de Slack. Después alguien pregunta "¿lo
podemos poner en Teams?" y hay que reescribir medio código: señal clara de
que la superficie y el runtime del agente quedaron acoplados.

La arquitectura correcta trata cada canal como un ADAPTADOR sobre un único
runtime:

    Slack event ─┐                                         ┌─▶ Slack blocks
    Teams activity ─┤  inbound     NormalizedEvent    outbound ├─▶ Teams adaptive card
    WhatsApp msg ─┼─ adapters ─▶  (actor, workspace, ─▶ renderers ┼─▶ WhatsApp buttons
    Voz (transcript) ─┤             conversation, ...)         ├─▶ "decí sí para confirmar"
    API request ─┘                     │                         └─▶ JSON
                                       ▼
                         DurableRuntime (Ejemplo 4): misma identidad,
                         memoria, permisos, sandbox y reglas de aprobación

La misma acción pendiente es un botón en Slack, una card en Teams y un
"decí sí" en voz: misma acción, mismo estado, distinto render. Y la decisión
puede llegar por otro canal distinto al de origen: lo que importa es la
identidad, el permiso y el fingerprint, no la superficie.

Uso:
    python 05_channel_adapters.py
"""

from __future__ import annotations

import importlib
import json
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

durable = importlib.import_module("04_durable_tasks")

APPROVE_PERMISSION = "approve:deploy"


class AdapterError(ValueError):
    """Payload que el adaptador no sabe normalizar (se responde 400, no se reintenta)."""


@dataclass(frozen=True)
class NormalizedEvent:
    """Lo único que ve el harness. Ningún campo depende del canal."""

    actor: str                       # identidad interna, no el user id del canal
    workspace: str
    conversation: str
    message: str
    surface: str
    attachments: tuple[str, ...] = ()
    permissions: frozenset[str] = frozenset()
    # Respuesta a algo pendiente (botón, card, "sí" por voz):
    decision: dict[str, Any] | None = None


@dataclass
class IdentityDirectory:
    """Mapea identidades de cada canal a una identidad interna con permisos.
    En producción: SSO/SCIM. Nunca confíes en el nombre que manda el canal."""

    links: dict[tuple[str, str], str] = field(default_factory=dict)   # (surface, channel_id) → actor
    permissions: dict[str, frozenset[str]] = field(default_factory=dict)

    def resolve(self, surface: str, channel_user: str) -> tuple[str, frozenset[str]]:
        actor = self.links.get((surface, channel_user))
        if actor is None:
            raise AdapterError(f"usuario de {surface} sin identidad vinculada: {channel_user}")
        return actor, self.permissions.get(actor, frozenset())


# ---------------------------------------------------------------------------
# Inbound: payload del canal → NormalizedEvent
# ---------------------------------------------------------------------------

def _require(payload: dict, *keys: str) -> None:
    missing = [k for k in keys if k not in payload]
    if missing:
        raise AdapterError(f"faltan campos: {missing}")


def from_slack(payload: dict, ids: IdentityDirectory) -> NormalizedEvent:
    if payload.get("type") == "block_actions":          # click en un botón
        action = payload["actions"][0]
        actor, perms = ids.resolve("slack", payload["user"]["id"])
        value = json.loads(action["value"])
        return NormalizedEvent(actor, payload["team"]["id"], payload["channel"]["id"], "",
                               "slack", permissions=perms,
                               decision={**value, "approved": action["action_id"] == "approve"})
    event = payload.get("event", {})
    _require(event, "user", "text", "channel")
    actor, perms = ids.resolve("slack", event["user"])
    files = tuple(f["name"] for f in event.get("files", []))
    return NormalizedEvent(actor, payload.get("team_id", ""), event["channel"], event["text"],
                           "slack", files, perms)


def from_teams(activity: dict, ids: IdentityDirectory) -> NormalizedEvent:
    _require(activity, "from", "conversation")
    actor, perms = ids.resolve("teams", activity["from"]["aadObjectId"])
    tenant = activity.get("channelData", {}).get("tenant", {}).get("id", "")
    value = activity.get("value")
    decision = None
    if isinstance(value, dict) and "task_id" in value:   # Action.Submit de una card
        decision = dict(value)
    return NormalizedEvent(actor, tenant, activity["conversation"]["id"],
                           activity.get("text", ""), "teams", permissions=perms, decision=decision)


def from_whatsapp(message: dict, ids: IdentityDirectory) -> NormalizedEvent:
    _require(message, "from", "type")
    actor, perms = ids.resolve("whatsapp", message["from"])
    if message["type"] == "interactive":
        reply = message["interactive"]["button_reply"]
        value = json.loads(reply["id"])
        text = reply["title"]
        decision = value if "task_id" in value else None
    else:
        text, decision = message.get("text", {}).get("body", ""), None
    return NormalizedEvent(actor, "whatsapp", message["from"], text, "whatsapp",
                           permissions=perms, decision=decision)


_YES = re.compile(r"^\s*(s[ií]|confirmo|dale|aprobado)\b", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|cancel[aá]|rechaz)", re.IGNORECASE)


def from_voice(event: dict, ids: IdentityDirectory, pending: dict | None = None) -> NormalizedEvent:
    """El transcript no trae botones: "sí"/"no" se interpreta contra lo que
    está pendiente en ESA llamada (el adaptador conoce el contexto de la sesión)."""
    _require(event, "caller_id", "call_id", "transcript")
    actor, perms = ids.resolve("voice", event["caller_id"])
    text = event["transcript"]
    decision = None
    if pending and pending.get("type") == "pending_action":
        if _YES.match(text) or _NO.match(text):
            decision = {"task_id": pending["task_id"], "fingerprint": pending["fingerprint"],
                        "approved": bool(_YES.match(text))}
    elif pending and pending.get("type") == "question":
        match = next((o for o in pending["options"] if o.lower() in text.lower()), None)
        if match:
            decision = {"task_id": pending["task_id"], "answer": match}
    return NormalizedEvent(actor, "voice", event["call_id"], text, "voice",
                           permissions=perms, decision=decision)


def from_api(body: dict, ids: IdentityDirectory) -> NormalizedEvent:
    _require(body, "user", "conversation", "message")
    actor, perms = ids.resolve("api", body["user"])
    return NormalizedEvent(actor, body.get("workspace", ""), body["conversation"], body["message"],
                           "api", tuple(body.get("attachments", [])), perms, body.get("decision"))


# ---------------------------------------------------------------------------
# Outbound: mensaje del runtime → formato del canal
# ---------------------------------------------------------------------------

def _summary(msg: dict) -> str:
    kind = msg["type"]
    if kind == "pending_action":
        args = ", ".join(f"{k}={v}" for k, v in msg["args"].items())
        return f"Necesito aprobación para {msg['tool']}({args}): {msg['reason']}"
    if kind == "question":
        return msg["question"]
    if kind == "done":
        return f"Listo: tarea {msg['task_id']} completada."
    if kind == "failed":
        return f"La tarea {msg['task_id']} falló: {msg['error']}"
    return msg.get("text", "")


def _decision_value(msg: dict, approved: bool | None = None, answer: str | None = None) -> str:
    value: dict[str, Any] = {"task_id": msg["task_id"]}
    if answer is not None:
        value["answer"] = answer
    else:
        value["fingerprint"] = msg["fingerprint"]
        if approved is not None:
            value["approved"] = approved
    return json.dumps(value)


def render_slack(msg: dict) -> dict:
    blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": _summary(msg)}}]
    if msg["type"] == "pending_action":
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "style": "primary", "action_id": "approve",
             "text": {"type": "plain_text", "text": "Aprobar"}, "value": _decision_value(msg)},
            {"type": "button", "style": "danger", "action_id": "reject",
             "text": {"type": "plain_text", "text": "Rechazar"}, "value": _decision_value(msg)},
        ]})
    elif msg["type"] == "question":
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "action_id": f"answer_{i}", "text": {"type": "plain_text", "text": o},
             "value": _decision_value(msg, answer=o)} for i, o in enumerate(msg["options"])]})
    return {"channel": msg["origin"]["conversation"], "blocks": blocks}


def render_teams(msg: dict) -> dict:
    card: dict[str, Any] = {"type": "AdaptiveCard", "version": "1.5",
                            "body": [{"type": "TextBlock", "text": _summary(msg), "wrap": True}]}
    if msg["type"] == "pending_action":
        card["actions"] = [
            {"type": "Action.Submit", "title": t, "data": json.loads(_decision_value(msg, approved=a))}
            for t, a in (("Aprobar", True), ("Rechazar", False))]
    elif msg["type"] == "question":
        card["actions"] = [{"type": "Action.Submit", "title": o,
                            "data": json.loads(_decision_value(msg, answer=o))} for o in msg["options"]]
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def render_whatsapp(msg: dict) -> dict:
    if msg["type"] == "pending_action":
        buttons = [("Aprobar", True), ("Rechazar", False)]
        rows = [{"type": "reply", "reply": {"id": _decision_value(msg, approved=a), "title": t}}
                for t, a in buttons]
    elif msg["type"] == "question" and len(msg["options"]) <= 3:   # límite de WhatsApp
        rows = [{"type": "reply", "reply": {"id": _decision_value(msg, answer=o), "title": o[:20]}}
                for o in msg["options"]]
    else:
        text = _summary(msg)
        if msg["type"] == "question":
            text += "\n" + "\n".join(f"- {o}" for o in msg["options"])
        return {"type": "text", "text": {"body": text}}
    return {"type": "interactive", "interactive": {
        "type": "button", "body": {"text": _summary(msg)}, "action": {"buttons": rows}}}


def render_voice(msg: dict) -> str:
    text = _summary(msg)
    if msg["type"] == "pending_action":
        return f"{text}. Decí sí para confirmar o no para cancelar."
    if msg["type"] == "question":
        return f"{text} Opciones: {', '.join(msg['options'])}."
    return text


def render_api(msg: dict) -> dict:
    return {k: v for k, v in msg.items() if k != "origin"}


INBOUND: dict[str, Callable[..., NormalizedEvent]] = {
    "slack": from_slack, "teams": from_teams, "whatsapp": from_whatsapp, "api": from_api,
}
RENDERERS: dict[str, Callable[[dict], Any]] = {
    "slack": render_slack, "teams": render_teams, "whatsapp": render_whatsapp,
    "voice": render_voice, "api": render_api,
}


# ---------------------------------------------------------------------------
# Gateway: un runtime, N canales
# ---------------------------------------------------------------------------

Planner = Callable[[NormalizedEvent], list]          # evento → plan (en producción, el LLM)
Sender = Callable[[str, Any], None]                   # (surface, payload renderizado)


class AgentGateway:
    def __init__(self, store: Any, execute: Any, needs_approval: Any, planner: Planner,
                 send: Sender, ids: IdentityDirectory) -> None:
        self.ids = ids
        self.planner = planner
        self.send = send
        self.runtime = durable.DurableRuntime(store, execute, needs_approval, self.deliver)
        self.store = store
        self._counter = 0

    def deliver(self, msg: dict) -> None:
        surface = msg["origin"]["surface"]
        self.send(surface, RENDERERS[surface](msg))

    def pending_for(self, task_id: str) -> dict | None:
        return self.store.load(task_id).pending

    def handle(self, event: NormalizedEvent, now: datetime) -> Any:
        """El harness solo opera sobre NormalizedEvent."""
        if event.decision:
            return self._handle_decision(event, now)
        self._counter += 1
        task = durable.Task(f"t-{self._counter:03d}", event.message, self.planner(event),
                            origin={"surface": event.surface, "conversation": event.conversation,
                                    "actor": event.actor})
        return self.runtime.start(task, now)

    def _handle_decision(self, event: NormalizedEvent, now: datetime) -> Any:
        d = event.decision
        if "answer" in d:
            return self.runtime.on_answer(d["task_id"], d["answer"], event.actor, now)
        # Aprobar es un permiso de la identidad, no del canal por el que llega
        if APPROVE_PERMISSION not in event.permissions:
            raise PermissionError(f"{event.actor} no tiene {APPROVE_PERMISSION}")
        return self.runtime.on_decision(d["task_id"], bool(d.get("approved")), d["fingerprint"],
                                        event.actor, now)


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

def demo_directory() -> IdentityDirectory:
    return IdentityDirectory(
        links={("slack", "U01LUCIA"): "lucia", ("teams", "aad-lucia"): "lucia",
               ("voice", "+5491100000000"): "lucia", ("slack", "U02BOB"): "bob",
               ("whatsapp", "5491100000001"): "bob", ("api", "svc-ci"): "ci-bot"},
        permissions={"lucia": frozenset({APPROVE_PERMISSION})},
    )


def main() -> None:
    now = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    ids = demo_directory()
    sent: list[tuple[str, Any]] = []

    def planner(event: NormalizedEvent) -> list:
        return [durable.Step("ask", "ask_human", question="¿Staging o production?",
                             options=["staging", "production"]),
                durable.Step("tool", "deploy.rollout", {"service": "payments-api", "pods": 3})]

    with tempfile.TemporaryDirectory() as tmp:
        gw = AgentGateway(durable.FileTaskStore(Path(tmp)),
                          execute=lambda tool, args, key: {"ok": True},
                          needs_approval=lambda tool, args: "rollout" if tool == "deploy.rollout" else None,
                          planner=planner, send=lambda s, p: sent.append((s, p)), ids=ids)

        print("=== 1. Bob pide un deploy desde Slack (evento normalizado) ===")
        slack_event = {"team_id": "T-acme", "event": {"type": "message", "user": "U02BOB",
                                                      "channel": "C-deploys", "text": "deployá payments-api"}}
        event = from_slack(slack_event, ids)
        print(f"  {event.actor=} {event.surface=} {event.conversation=}")
        task = gw.handle(event, now)
        print(f"  estado: {task.status} · Slack recibe: {sent[-1][1]['blocks'][0]['text']['text']}")

        print("\n=== 2. Bob responde con el botón de Slack ===")
        answer_value = sent[-1][1]["blocks"][1]["elements"][1]["value"]
        click = {"type": "block_actions", "user": {"id": "U02BOB"}, "team": {"id": "T-acme"},
                 "channel": {"id": "C-deploys"},
                 "actions": [{"action_id": "answer_1", "value": answer_value}]}
        gw.handle(from_slack(click, ids), now + timedelta(minutes=2))
        pending = gw.pending_for(task.id)
        print(f"  pendiente: {pending['type']} {pending['tool']}")

        print("\n=== 3. La MISMA acción pendiente en cada superficie ===")
        msg = {**pending, "origin": task.origin}
        print(f"  slack    → botones: {[e['text']['text'] for e in render_slack(msg)['blocks'][1]['elements']]}")
        card = render_teams(msg)["attachments"][0]["content"]
        print(f"  teams    → card con: {[a['title'] for a in card['actions']]}")
        wa = render_whatsapp(msg)["interactive"]["action"]["buttons"]
        print(f"  whatsapp → botones: {[b['reply']['title'] for b in wa]}")
        print(f"  voz      → {render_voice(msg)!r}")

        print("\n=== 4. Bob intenta aprobar (no tiene permiso) ===")
        bob_click = {**click, "actions": [{"action_id": "approve",
                                           "value": render_slack(msg)["blocks"][1]["elements"][0]["value"]}]}
        try:
            gw.handle(from_slack(bob_click, ids), now + timedelta(minutes=3))
        except PermissionError as exc:
            print(f"  rechazado: {exc}")

        print("\n=== 5. Lucía aprueba por TELÉFONO; la tarea había empezado en Slack ===")
        voice = from_voice({"caller_id": "+5491100000000", "call_id": "call-9",
                            "transcript": "Sí, dale"}, ids, pending=pending)
        task = gw.handle(voice, now + timedelta(minutes=20))
        print(f"  decisión normalizada: approved={voice.decision['approved']} · estado: {task.status}")
        print(f"  aviso final en la superficie de origen ({sent[-1][0]}): "
              f"{sent[-1][1]['blocks'][0]['text']['text']}")
        print(f"  aprobaciones registradas: {[(a['actor'], a['approved']) for a in task.approvals]}")


if __name__ == "__main__":
    main()
