import json

import pytest

from governed_mcp.audit import AuditLog, verify_chain
from governed_mcp.guardrails import GuardrailViolation
from governed_mcp.policy import AccessDenied


def test_allowed_query_is_audited_with_rows_and_datasets(service, principal):
    service.query_dataset(principal("analyst"), "SELECT ticker FROM companies LIMIT 4")
    [entry] = service.audit.read()
    assert entry["principal"] == "alice"
    assert entry["role"] == "analyst"
    assert entry["tool"] == "query_dataset"
    assert entry["decision"] == "allow"
    assert entry["datasets"] == ["companies"]
    assert entry["rows_returned"] == 4
    assert entry["query_sha256"] and entry["latency_ms"] is not None


def test_denials_are_audited_with_reason(service, principal):
    with pytest.raises(GuardrailViolation):
        service.query_dataset(principal("analyst"), "DELETE FROM companies")
    with pytest.raises(AccessDenied):
        service.describe_dataset(principal("analyst"), "esg_scores")
    entries = service.audit.read()
    assert [e["decision"] for e in entries] == ["deny", "deny"]
    assert "forbidden operation" in entries[0]["reason"] or "read-only" in entries[0]["reason"]
    assert entries[1]["datasets"] == ["esg_scores"]


def test_database_errors_are_audited_as_error(service, principal):
    with pytest.raises(Exception, match="no_such_column"):
        service.query_dataset(principal("analyst"), "SELECT no_such_column FROM companies")
    assert service.audit.read()[-1]["decision"] == "error"


def test_audit_never_contains_row_values(service, principal):
    result = service.query_dataset(principal("data_steward"), "SELECT ir_contact_email FROM companies LIMIT 1")
    email = result["rows"][0][0]
    assert email not in service.audit.path.read_text(encoding="utf-8")


def test_audit_is_append_only_hash_chain(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    for i in range(3):
        log.record(principal="p", role="r", tool="t", decision="allow", rows_returned=i)
    records = log.read()
    assert verify_chain(records)

    # A new AuditLog instance continues the existing chain rather than restarting it.
    AuditLog(tmp_path / "audit.jsonl").record(principal="p", role="r", tool="t", decision="deny")
    assert verify_chain(log.read())

    tampered = log.read()
    tampered[1]["rows_returned"] = 999
    assert not verify_chain(tampered)
    assert not verify_chain(records[:1] + records[2:])  # deleted line


def test_audit_lines_are_valid_json(service, principal):
    service.list_datasets(principal("analyst"))
    for line in service.audit.path.read_text(encoding="utf-8").splitlines():
        json.loads(line)


def test_metrics_count_calls_and_denials(service, principal):
    service.list_datasets(principal("analyst"))
    with pytest.raises(GuardrailViolation):
        service.query_dataset(principal("analyst"), "DROP TABLE companies")
    text = service.metrics.render()
    assert 'mcp_tool_calls_total{tool="list_datasets",decision="allow"} 1' in text
    assert 'mcp_tool_calls_total{tool="query_dataset",decision="deny"} 1' in text
    assert 'mcp_tool_latency_ms_count{tool="query_dataset"} 1' in text
