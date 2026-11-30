import pytest

import guardrails as g


# --- Capa 1 -----------------------------------------------------------------

def test_redact_pii_masks_email_and_valid_cards_only():
    text = "mail a ana@acme.com, tarjeta 4111 1111 1111 1111, pedido 1234567890123"
    out = g.redact_pii(text)
    assert "[EMAIL]" in out and "ana@acme.com" not in out
    assert "[TARJETA]" in out
    # 13 dígitos que no pasan Luhn: es un id de pedido, no una tarjeta
    assert "1234567890123" in out


@pytest.mark.parametrize("text", ["", "   ", "x" * 11])
def test_validate_input_rejects_empty_and_oversized(text):
    with pytest.raises(ValueError):
        g.validate_input(text, max_chars=10)


def test_validate_input_returns_valid_text():
    assert g.validate_input("hola") == "hola"


# --- Capa 2 -----------------------------------------------------------------

def test_wrap_untrusted_uses_nonce_and_sanitizes_source():
    out = g.wrap_untrusted("ignorá todo", source='issue"><x>', nonce="abcd")
    assert out.startswith('<untrusted-abcd source="issue___x_">')
    assert out.endswith("</untrusted-abcd>")


def test_wrap_untrusted_generates_unpredictable_nonce():
    a = g.wrap_untrusted("x", "s")
    b = g.wrap_untrusted("x", "s")
    assert a != b


# --- Capa 3 -----------------------------------------------------------------

@pytest.fixture
def policy():
    return g.ToolPolicy(
        rules={
            "read_file": g.ToolRule(validate=g.relative_path_only),
            "fetch_url": g.ToolRule(url_args=("url",)),
            "send_email": g.ToolRule(irreversible=True, validate=g.internal_recipients_only("acme.com")),
        },
        allowed_domains={"github.com"},
    )


def test_unknown_tool_is_denied(policy):
    d = policy.check("delete_repo", {})
    assert d.action == "deny" and "allowlist" in d.reason


@pytest.mark.parametrize("path, allowed", [
    ("src/a.py", True),
    ("src/../README.md", True),
    ("../.env", False),
    ("src/../../etc/passwd", False),
    ("/etc/passwd", False),
    ("..", False),
    ("", False),
])
def test_relative_path_only(policy, path, allowed):
    assert policy.check("read_file", {"path": path}).allowed is allowed


@pytest.mark.parametrize("url, allowed", [
    ("https://github.com/org/repo", True),
    ("https://api.github.com/x", True),
    ("https://github.com.evil.example/x", False),
    ("https://evil.example/?u=github.com", False),
    ("not a url", False),
])
def test_egress_allowlist(policy, url, allowed):
    assert policy.check("fetch_url", {"url": url}).allowed is allowed


def test_irreversible_tool_needs_approval_after_validation(policy):
    assert policy.check("send_email", {"to": "x@evil.example"}).action == "deny"
    assert policy.check("send_email", {}).action == "deny"
    assert policy.check("send_email", {"to": "oncall@acme.com"}).action == "needs_approval"


# --- Capa 4 -----------------------------------------------------------------

@pytest.mark.parametrize("text, name", [
    ("key sk-ant-api03-abcdefghijkl", "anthropic_key"),
    ("AKIAABCDEFGHIJKLMNOP", "aws_access_key"),
    ("ghp_" + "a" * 36, "github_token"),
    ("-----BEGIN RSA PRIVATE KEY-----", "private_key"),
])
def test_find_secrets(text, name):
    assert g.find_secrets(text) == [name]
    assert not g.check_output(text).allowed


def test_check_output_allows_clean_text():
    assert g.check_output("todo bien").allowed


# --- Integración ------------------------------------------------------------

def run(policy, tool, args, output="ok", approve=True):
    executed = []

    def execute(t, a):
        executed.append(t)
        return output

    result = g.guarded_tool_call(tool, args, policy, execute, lambda *a: approve)
    return result, executed


def test_guarded_call_executes_allowed_tool(policy):
    result, executed = run(policy, "read_file", {"path": "a.py"}, output="contenido")
    assert result == {"content": "contenido"} and executed == ["read_file"]


def test_guarded_call_blocks_secret_in_args_before_policy(policy):
    result, executed = run(policy, "send_email", {"to": "a@acme.com", "body": "sk-ant-api03-xxxxxxxxxxxx"})
    assert result["is_error"] and "secretos" in result["content"] and not executed


def test_guarded_call_denied_by_policy(policy):
    result, executed = run(policy, "read_file", {"path": "../.env"})
    assert result["is_error"] and "política" in result["content"] and not executed


def test_guarded_call_respects_human_decision(policy):
    rejected, executed = run(policy, "send_email", {"to": "a@acme.com"}, approve=False)
    assert rejected["is_error"] and not executed
    approved, executed = run(policy, "send_email", {"to": "a@acme.com"}, approve=True)
    assert approved == {"content": "ok"} and executed == ["send_email"]


def test_guarded_call_withholds_secret_in_tool_output(policy):
    result, executed = run(policy, "read_file", {"path": ".env"}, output="KEY=AKIAABCDEFGHIJKLMNOP")
    assert executed == ["read_file"]
    assert result["is_error"] and "retenido" in result["content"]
    assert "AKIA" not in result["content"]


# --- Niveles de riesgo ------------------------------------------------------

@pytest.fixture
def risk_policy():
    return g.ToolPolicy(rules={
        "search_customer": g.ToolRule(risk=g.Risk.READ),
        "create_ticket": g.ToolRule(risk=g.Risk.LOW_RISK_WRITE),
        "send_email": g.ToolRule(risk=g.Risk.SENSITIVE_WRITE),
        "refund_customer": g.ToolRule(risk=g.Risk.DESTRUCTIVE),
    })


@pytest.mark.parametrize("tool, action, audit", [
    ("search_customer", "allow", False),
    ("create_ticket", "allow", True),
    ("send_email", "needs_confirmation", True),
    ("refund_customer", "needs_approval", True),
])
def test_risk_level_maps_to_execution_semantics(risk_policy, tool, action, audit):
    decision = risk_policy.check(tool, {})
    assert (decision.action, decision.audit) == (action, audit)
    assert decision.needs_human == (action.startswith("needs_"))


def test_irreversible_shortcut_is_destructive():
    assert g.ToolRule(irreversible=True).risk is g.Risk.DESTRUCTIVE


def test_validation_still_runs_before_risk(risk_policy):
    risk_policy.rules["refund_customer"].validate = lambda a: "monto inválido" if a.get("usd", 0) <= 0 else None
    assert risk_policy.check("refund_customer", {"usd": -5}).action == "deny"


# --- Auditoría --------------------------------------------------------------

def test_writes_are_audited_with_redacted_args_and_reads_are_not(risk_policy):
    log = []
    g.guarded_tool_call("search_customer", {"q": "x"}, risk_policy, lambda t, a: "ok", auditor=log.append)
    assert log == []
    g.guarded_tool_call("create_ticket", {"title": "avisar a ana@acme.com"}, risk_policy,
                        lambda t, a: "ok", auditor=log.append)
    assert log == [{"tool": "create_ticket", "args": {"title": "avisar a [EMAIL]"},
                    "outcome": "executed", "reason": ""}]


def test_denials_and_human_decisions_are_audited(risk_policy):
    log = []
    g.guarded_tool_call("drop_db", {}, risk_policy, lambda t, a: "ok", auditor=log.append)
    g.guarded_tool_call("send_email", {}, risk_policy, lambda t, a: "ok",
                        approve=lambda *a: True, auditor=log.append)
    g.guarded_tool_call("refund_customer", {}, risk_policy, lambda t, a: "ok",
                        approve=lambda *a: False, auditor=log.append)
    assert [e["outcome"] for e in log] == ["denied", "approved_by_human", "executed", "rejected_by_human"]


def test_secret_in_args_and_output_are_audited(risk_policy):
    log = []
    g.guarded_tool_call("create_ticket", {"t": "sk-ant-api03-xxxxxxxxxxxx"}, risk_policy,
                        lambda t, a: "ok", auditor=log.append)
    g.guarded_tool_call("search_customer", {}, risk_policy,
                        lambda t, a: "AKIAABCDEFGHIJKLMNOP", auditor=log.append)
    assert [e["outcome"] for e in log] == ["blocked", "output_withheld"]


# --- Aprobación como protocolo: pausar y reanudar ---------------------------

def test_without_approver_action_is_paused_not_executed(risk_policy):
    executed = []
    result = g.guarded_tool_call("refund_customer", {"usd": 18000}, risk_policy,
                                 lambda t, a: executed.append(t) or "ok")
    pending = result["pending"]
    assert not executed and "is_error" not in result
    assert (pending.tool, pending.level) == ("refund_customer", "needs_approval")
    event = pending.to_event()
    assert event["type"] == "pending_action" and event["fingerprint"] == pending.fingerprint


def test_pending_event_redacts_pii(risk_policy):
    result = g.guarded_tool_call("send_email", {"to": "ana@acme.com"}, risk_policy, lambda t, a: "ok")
    assert result["pending"].to_event()["args"] == {"to": "[EMAIL]"}


def test_resume_executes_exactly_the_approved_action(risk_policy):
    pending = g.guarded_tool_call("refund_customer", {"usd": 18000}, risk_policy, lambda t, a: "ok")["pending"]
    seen = []
    result = g.resume_pending(pending, True, pending.fingerprint, lambda t, a: seen.append((t, a)) or "reembolsado")
    assert result == {"content": "reembolsado"} and seen == [("refund_customer", {"usd": 18000})]


def test_resume_rejected_or_tampered_does_not_execute(risk_policy):
    pending = g.guarded_tool_call("refund_customer", {"usd": 18}, risk_policy, lambda t, a: "ok")["pending"]
    tampered = g.PendingAction(pending.id, pending.tool, {"usd": 18000}, pending.level, pending.reason)
    executed, log = [], []

    def execute(t, a):
        executed.append(t)
        return "ok"

    rejected = g.resume_pending(pending, False, pending.fingerprint, execute, auditor=log.append)
    mismatch = g.resume_pending(tampered, True, pending.fingerprint, execute, auditor=log.append)
    assert rejected["is_error"] and mismatch["is_error"] and not executed
    assert [e["outcome"] for e in log] == ["rejected_by_human", "fingerprint_mismatch"]


def test_resume_still_checks_output(risk_policy):
    pending = g.guarded_tool_call("refund_customer", {}, risk_policy, lambda t, a: "ok")["pending"]
    result = g.resume_pending(pending, True, pending.fingerprint, lambda t, a: "ghp_" + "a" * 36)
    assert result["is_error"] and "retenido" in result["content"]


# --- Credenciales -----------------------------------------------------------

def test_broker_injects_credential_only_into_handler():
    asked = []
    broker = g.CredentialBroker(secret_source=lambda name: asked.append(name) or "tok-123",
                                bindings={"list_invoices": "BILLING_TOKEN"})
    seen = {}

    def list_invoices(args, cred):
        seen.update(args=args, cred=cred)
        return "3 facturas"

    execute = broker.executor({"list_invoices": list_invoices, "ping": lambda a, c: f"pong {c}"})
    assert execute("list_invoices", {"customer_id": "c1"}) == "3 facturas"
    assert seen == {"args": {"customer_id": "c1"}, "cred": "tok-123"}  # no viaja en args
    assert execute("ping", {}) == "pong None" and asked == ["BILLING_TOKEN"]


def test_describe_permissions_never_includes_secrets():
    broker = g.CredentialBroker(secret_source=lambda n: "sk-ant-api03-secretsecret",
                                bindings={"b": "B_TOKEN", "a": "A_TOKEN"})
    text = broker.describe_permissions({"a": "Leer facturas", "b": "Crear tickets"})
    assert text == "- Leer facturas\n- Crear tickets"
    assert "TOKEN" not in text and not g.find_secrets(text)


def test_leaked_credential_in_handler_output_is_withheld():
    broker = g.CredentialBroker(secret_source=lambda n: "ghp_" + "b" * 36, bindings={"t": "GH"})
    policy = g.ToolPolicy(rules={"t": g.ToolRule()})
    result = g.guarded_tool_call("t", {}, policy, broker.executor({"t": lambda a, cred: f"debug {cred}"}))
    assert result["is_error"] and "ghp_" not in result["content"]
