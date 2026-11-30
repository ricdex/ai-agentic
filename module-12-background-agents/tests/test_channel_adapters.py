import importlib
import json
from datetime import UTC, datetime

import pytest

ch = importlib.import_module("05_channel_adapters")
d = importlib.import_module("04_durable_tasks")

NOW = datetime(2026, 11, 30, tzinfo=UTC)
PENDING = {"type": "pending_action", "task_id": "t-001", "step": 1, "tool": "deploy",
           "args": {"pods": 3}, "reason": "riesgo", "fingerprint": "fp1",
           "origin": {"surface": "slack", "conversation": "C1"}}
QUESTION = {"type": "question", "task_id": "t-001", "step": 0, "question": "¿Dónde?",
            "options": ["staging", "production"], "origin": {"surface": "slack", "conversation": "C1"}}


@pytest.fixture
def ids():
    return ch.demo_directory()


# --- identidad ----------------------------------------------------------------

def test_unknown_channel_user_is_rejected(ids):
    with pytest.raises(ch.AdapterError):
        ids.resolve("slack", "U-desconocido")
    assert ids.resolve("teams", "aad-lucia") == ("lucia", frozenset({ch.APPROVE_PERMISSION}))
    assert ids.resolve("slack", "U02BOB") == ("bob", frozenset())


# --- inbound --------------------------------------------------------------------

def test_slack_message_and_files(ids):
    e = ch.from_slack({"team_id": "T", "event": {"user": "U02BOB", "text": "hola", "channel": "C1",
                                                 "files": [{"name": "log.txt"}]}}, ids)
    assert (e.actor, e.workspace, e.conversation, e.message, e.surface, e.attachments) == \
        ("bob", "T", "C1", "hola", "slack", ("log.txt",))
    with pytest.raises(ch.AdapterError):
        ch.from_slack({"event": {"text": "x"}}, ids)


def test_slack_button_becomes_decision(ids):
    value = json.dumps({"task_id": "t-001", "fingerprint": "fp1"})
    e = ch.from_slack({"type": "block_actions", "user": {"id": "U01LUCIA"}, "team": {"id": "T"},
                       "channel": {"id": "C1"}, "actions": [{"action_id": "reject", "value": value}]}, ids)
    assert e.decision == {"task_id": "t-001", "fingerprint": "fp1", "approved": False}


def test_teams_message_and_card_submit(ids):
    base = {"from": {"aadObjectId": "aad-lucia"}, "conversation": {"id": "19:abc"},
            "channelData": {"tenant": {"id": "tenant-1"}}}
    e = ch.from_teams({**base, "text": "hola"}, ids)
    assert (e.actor, e.workspace, e.message, e.decision) == ("lucia", "tenant-1", "hola", None)
    e = ch.from_teams({**base, "value": {"task_id": "t-001", "fingerprint": "fp1", "approved": True}}, ids)
    assert e.decision["approved"] is True
    with pytest.raises(ch.AdapterError):
        ch.from_teams({"text": "x"}, ids)


def test_whatsapp_text_and_button(ids):
    e = ch.from_whatsapp({"from": "5491100000001", "type": "text", "text": {"body": "hola"}}, ids)
    assert (e.actor, e.message, e.decision) == ("bob", "hola", None)
    reply = {"id": json.dumps({"task_id": "t-001", "answer": "staging"}), "title": "staging"}
    e = ch.from_whatsapp({"from": "5491100000001", "type": "interactive",
                          "interactive": {"button_reply": reply}}, ids)
    assert e.decision == {"task_id": "t-001", "answer": "staging"}
    e = ch.from_whatsapp({"from": "5491100000001", "type": "interactive",
                          "interactive": {"button_reply": {"id": "{}", "title": "x"}}}, ids)
    assert e.decision is None


@pytest.mark.parametrize("transcript, approved", [("Sí, dale", True), ("si", True),
                                                  ("confirmo", True), ("No, cancelá", False)])
def test_voice_yes_no_against_pending(ids, transcript, approved):
    e = ch.from_voice({"caller_id": "+5491100000000", "call_id": "c", "transcript": transcript},
                      ids, pending=PENDING)
    assert e.decision == {"task_id": "t-001", "fingerprint": "fp1", "approved": approved}


def test_voice_without_clear_answer_or_pending(ids):
    call = {"caller_id": "+5491100000000", "call_id": "c", "transcript": "esperá un momento"}
    assert ch.from_voice(call, ids, pending=PENDING).decision is None
    assert ch.from_voice({**call, "transcript": "sí"}, ids).decision is None
    e = ch.from_voice({**call, "transcript": "en production por favor"}, ids, pending=QUESTION)
    assert e.decision == {"task_id": "t-001", "answer": "production"}


def test_api_adapter(ids):
    e = ch.from_api({"user": "svc-ci", "conversation": "run-1", "message": "deploy",
                     "attachments": ["a"], "decision": None}, ids)
    assert (e.actor, e.surface, e.attachments) == ("ci-bot", "api", ("a",))
    with pytest.raises(ch.AdapterError):
        ch.from_api({"user": "svc-ci"}, ids)


# --- outbound -------------------------------------------------------------------

def test_slack_render_pending_and_question():
    blocks = ch.render_slack(PENDING)["blocks"]
    assert [b["action_id"] for b in blocks[1]["elements"]] == ["approve", "reject"]
    assert json.loads(blocks[1]["elements"][0]["value"]) == {"task_id": "t-001", "fingerprint": "fp1"}
    q = ch.render_slack(QUESTION)["blocks"][1]["elements"]
    assert [json.loads(b["value"])["answer"] for b in q] == ["staging", "production"]
    done = ch.render_slack({"type": "done", "task_id": "t-001", "origin": PENDING["origin"]})
    assert len(done["blocks"]) == 1 and "completada" in done["blocks"][0]["text"]["text"]


def test_teams_render():
    card = ch.render_teams(PENDING)["attachments"][0]["content"]
    assert [a["data"]["approved"] for a in card["actions"]] == [True, False]
    q = ch.render_teams(QUESTION)["attachments"][0]["content"]
    assert [a["data"]["answer"] for a in q["actions"]] == ["staging", "production"]
    assert "actions" not in ch.render_teams({"type": "text", "text": "hola"})["attachments"][0]["content"]


def test_whatsapp_render_buttons_and_text_fallback():
    assert len(ch.render_whatsapp(PENDING)["interactive"]["action"]["buttons"]) == 2
    assert ch.render_whatsapp(QUESTION)["type"] == "interactive"
    many = {**QUESTION, "options": ["a", "b", "c", "d"]}
    out = ch.render_whatsapp(many)
    assert out["type"] == "text" and "- d" in out["text"]["body"]
    failed = ch.render_whatsapp({"type": "failed", "task_id": "t", "error": "x"})
    assert "falló" in failed["text"]["body"]


def test_voice_and_api_render():
    assert ch.render_voice(PENDING).endswith("Decí sí para confirmar o no para cancelar.")
    assert "Opciones: staging, production." in ch.render_voice(QUESTION)
    assert ch.render_voice({"type": "text", "text": "hola"}) == "hola"
    assert "origin" not in ch.render_api(PENDING)


# --- gateway ----------------------------------------------------------------------

def make_gateway(tmp_path, ids):
    sent = []
    gw = ch.AgentGateway(
        d.FileTaskStore(tmp_path), execute=lambda t, a, k: {"ok": True},
        needs_approval=lambda t, a: "riesgo" if t == "rollout" else None,
        planner=lambda e: [d.Step("ask", "ask_human", question="¿Dónde?", options=["staging", "production"]),
                           d.Step("tool", "rollout", {"pods": 3})],
        send=lambda s, p: sent.append((s, p)), ids=ids)
    return gw, sent


def test_gateway_full_flow_across_surfaces(tmp_path, ids):
    gw, sent = make_gateway(tmp_path, ids)
    start = ch.from_api({"user": "svc-ci", "conversation": "run-1", "message": "deploy"}, ids)
    task = gw.handle(start, NOW)
    assert task.status == d.WAITING_HUMAN and sent[-1][0] == "api"   # se renderiza en el origen
    gw.handle(ch.NormalizedEvent("ci-bot", "", "run-1", "", "api",
                                 decision={"task_id": task.id, "answer": "production"}), NOW)
    pending = gw.pending_for(task.id)
    # la aprobación llega por Teams aunque la tarea empezó por API
    approve = ch.from_teams({"from": {"aadObjectId": "aad-lucia"}, "conversation": {"id": "x"},
                             "value": {"task_id": task.id, "fingerprint": pending["fingerprint"],
                                       "approved": True}}, ids)
    task = gw.handle(approve, NOW)
    assert task.status == d.COMPLETED and task.approvals[0]["actor"] == "lucia"
    assert sent[-1] == ("api", {"type": "done", "task_id": task.id, "results": [
        {"answer": "production", "by": "ci-bot"}, {"ok": True}]})


def test_gateway_requires_approve_permission(tmp_path, ids):
    gw, _ = make_gateway(tmp_path, ids)
    task = gw.handle(ch.NormalizedEvent("bob", "w", "C", "deploy", "slack"), NOW)
    gw.handle(ch.NormalizedEvent("bob", "w", "C", "", "slack",
                                 decision={"task_id": task.id, "answer": "staging"}), NOW)
    fp = gw.pending_for(task.id)["fingerprint"]
    with pytest.raises(PermissionError):
        gw.handle(ch.NormalizedEvent("bob", "w", "C", "", "slack",
                                     decision={"task_id": task.id, "fingerprint": fp, "approved": True}), NOW)


def test_main_runs(capsys):
    ch.main()
    out = capsys.readouterr().out
    assert "bob no tiene approve:deploy" in out and "estado: completed" in out
