import importlib
from datetime import UTC, datetime, timedelta

import pytest

d = importlib.import_module("04_durable_tasks")

NOW = datetime(2026, 11, 30, tzinfo=UTC)


def plan(*steps):
    return list(steps)


def tool(name, **args):
    return d.Step("tool", name, args)


@pytest.fixture
def store(tmp_path):
    return d.FileTaskStore(tmp_path)


class Harness:
    def __init__(self, store, approval=None, transient=None, max_attempts=3):
        self.calls, self.out = [], []
        self.transient = dict(transient or {})
        self.rt = d.DurableRuntime(store, self.execute, approval or (lambda t, a: None),
                                   self.out.append, max_attempts=max_attempts,
                                   backoff=timedelta(seconds=10))

    def execute(self, tool, args, key):
        if self.transient.get(tool, 0) > 0:
            self.transient[tool] -= 1
            raise d.TransientError("503")
        self.calls.append((tool, key))
        return {"tool": tool}


def new_task(*steps, task_id="t1"):
    return d.Task(task_id, "goal", list(steps), origin={"surface": "slack", "conversation": "C1"})


# --- transiciones y serialización -------------------------------------------

def test_transitions_are_enforced():
    t = new_task()
    d.transition(t, d.WAITING_HUMAN)
    with pytest.raises(d.InvalidTransition):
        d.transition(t, d.COMPLETED)
    d.transition(t, d.RUNNING)
    d.transition(t, d.COMPLETED)
    with pytest.raises(d.InvalidTransition):
        d.transition(t, d.RUNNING)


def test_task_roundtrip_json():
    t = new_task(tool("a", x=1), d.Step("ask", "ask_human", question="q", options=["s", "p"]))
    back = d.Task.from_json(t.to_json())
    assert back == t and isinstance(back.plan[0], d.Step)


def test_fingerprint_depends_on_args():
    assert d.fingerprint(tool("a", x=1)) == d.fingerprint(tool("a", x=1))
    assert d.fingerprint(tool("a", x=1)) != d.fingerprint(tool("a", x=2))


# --- store --------------------------------------------------------------------

def test_store_versions_and_optimistic_concurrency(store):
    t = new_task()
    store.save(t)
    a, b = store.load("t1"), store.load("t1")
    store.save(a)
    with pytest.raises(d.VersionConflict):
        store.save(b)  # b leyó una versión vieja
    assert store.load("t1").version == 2 and store.load("t1").checkpoints == 2


def test_store_writes_atomically(store, tmp_path):
    store.save(new_task())
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t1.json"]  # sin .tmp sueltos
    assert [t.id for t in store.all()] == ["t1"]


# --- ejecución ---------------------------------------------------------------

def test_runs_all_steps_and_completes(store):
    h = Harness(store)
    t = h.rt.start(new_task(tool("a"), tool("b")), NOW)
    assert t.status == d.COMPLETED and [c[0] for c in h.calls] == ["a", "b"]
    assert [c[1] for c in h.calls] == ["t1:0", "t1:1"]  # clave de idempotencia por paso
    assert h.out[-1]["type"] == "done" and h.out[-1]["origin"]["surface"] == "slack"


def test_resume_after_crash_skips_completed_steps(store):
    h = Harness(store)
    t = new_task(tool("a"), tool("b"))
    t.completed["t1:0"] = {"tool": "a"}     # checkpoint previo al crash
    store.save(t)
    h.rt.advance("t1", NOW)
    assert [c[0] for c in h.calls] == ["b"]


def test_crash_before_checkpoint_retries_with_same_key(store):
    """El checkpoint solo garantiza at-least-once: la clave permite deduplicar afuera."""
    keys = []

    def crashing(tool, args, key):
        keys.append(key)
        if len(keys) == 1:
            raise RuntimeError("crash")
        return {}

    store.save(new_task(tool("a")))
    rt = d.DurableRuntime(store, crashing, lambda t, a: None, lambda m: None)
    with pytest.raises(RuntimeError):
        rt.advance("t1", NOW)
    rt.advance("t1", NOW)
    assert keys == ["t1:0", "t1:0"]


def test_idempotent_api_dedups_by_key():
    api = d.IdempotentAPI()
    assert api.call("a", "k1") is api.call("a", "k1")
    assert api.effects == ["a"]


# --- pregunta al humano --------------------------------------------------------

def test_ask_human_pauses_and_answer_resumes(store):
    h = Harness(store)
    ask = d.Step("ask", "ask_human", question="¿Dónde?", options=["staging", "production"])
    t = h.rt.start(new_task(ask, tool("deploy")), NOW)
    assert t.status == d.WAITING_HUMAN and h.out[-1]["type"] == "question" and not h.calls
    with pytest.raises(ValueError):
        h.rt.on_answer("t1", "qa", "ana", NOW)
    t = h.rt.on_answer("t1", "production", "ana", NOW)
    assert t.status == d.COMPLETED and t.completed["t1:0"] == {"answer": "production", "by": "ana"}


def test_answer_without_pending_question_is_rejected(store):
    h = Harness(store)
    h.rt.start(new_task(tool("a")), NOW)
    with pytest.raises(d.InvalidTransition):
        h.rt.on_answer("t1", "x", "ana", NOW)


# --- aprobación ----------------------------------------------------------------

def risky(tool_name, args):
    return "riesgoso" if tool_name == "rollout" else None


def test_policy_pauses_until_approved(store):
    h = Harness(store, approval=risky)
    t = h.rt.start(new_task(tool("build"), tool("rollout", pods=3)), NOW)
    msg = h.out[-1]
    assert t.status == d.WAITING_HUMAN and msg["type"] == "pending_action"
    assert [c[0] for c in h.calls] == ["build"]
    t = h.rt.on_decision("t1", True, msg["fingerprint"], "lucia", NOW)
    assert t.status == d.COMPLETED and t.approvals[0]["actor"] == "lucia"
    assert [c[0] for c in h.calls] == ["build", "rollout"]


def test_rejection_fails_task(store):
    h = Harness(store, approval=risky)
    h.rt.start(new_task(tool("rollout")), NOW)
    t = h.rt.on_decision("t1", False, h.out[-1]["fingerprint"], "lucia", NOW)
    assert t.status == d.FAILED and not h.calls and "rechazó" in h.out[-1]["error"]


def test_wrong_fingerprint_or_state_is_rejected(store):
    h = Harness(store, approval=risky)
    h.rt.start(new_task(tool("rollout")), NOW)
    with pytest.raises(PermissionError):
        h.rt.on_decision("t1", True, "otro", "lucia", NOW)
    h2 = Harness(d.FileTaskStore(store.dir / "x"))
    h2.rt.start(new_task(tool("a")), NOW)
    with pytest.raises(d.InvalidTransition):
        h2.rt.on_decision("t1", True, "fp", "lucia", NOW)


# --- errores transitorios --------------------------------------------------------

def test_transient_error_waits_with_backoff_and_tick_resumes(store):
    h = Harness(store, transient={"a": 2})
    t = h.rt.start(new_task(tool("a")), NOW)
    assert t.status == d.WAITING_API and t.retry_at == (NOW + timedelta(seconds=10)).isoformat()
    assert h.rt.tick(NOW) == []
    assert h.rt.tick(NOW + timedelta(seconds=10)) == ["t1"]
    t = store.load("t1")
    assert t.status == d.WAITING_API and t.retry_at == (NOW + timedelta(seconds=30)).isoformat()
    h.rt.tick(NOW + timedelta(seconds=30))
    t = store.load("t1")
    assert t.status == d.COMPLETED and len(t.failures) == 2 and t.attempts == 0


def test_exhausted_retries_fail(store):
    h = Harness(store, transient={"a": 5}, max_attempts=2)
    h.rt.start(new_task(tool("a")), NOW)
    h.rt.tick(NOW + timedelta(minutes=1))
    t = store.load("t1")
    assert t.status == d.FAILED and h.out[-1]["type"] == "failed" and "2 intentos" in h.out[-1]["error"]


def test_main_runs(capsys):
    d.main()
    out = capsys.readouterr().out
    assert "estado final: completed" in out and "['deploy.build', 'deploy.rollout', 'status.notify']" in out
