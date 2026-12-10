import pytest

from governed_mcp.guardrails import GuardrailViolation
from governed_mcp.policy import AccessDenied, authenticate


def test_unknown_or_missing_api_key_is_rejected(policies):
    with pytest.raises(AccessDenied):
        authenticate(policies, "not-a-real-key")
    with pytest.raises(AccessDenied):
        authenticate(policies, None)


def test_api_key_resolves_to_principal_and_role(principal):
    p = principal("analyst")
    assert (p.name, p.role_name) == ("alice", "analyst")


def test_list_datasets_only_shows_readable_datasets(service, principal):
    analyst = {d["name"] for d in service.list_datasets(principal("analyst"))}
    assert "esg_scores" not in analyst
    assert {"companies", "fundamentals", "market_prices"} <= analyst

    esg = {d["name"] for d in service.list_datasets(principal("esg_researcher"))}
    assert esg == {"companies", "esg_scores"}

    steward = {d["name"] for d in service.list_datasets(principal("data_steward"))}
    assert steward == set(service.catalog.datasets)


def test_describe_forbidden_dataset_is_denied_without_revealing_existence(service, principal):
    with pytest.raises(AccessDenied) as forbidden:
        service.describe_dataset(principal("analyst"), "esg_scores")
    with pytest.raises(AccessDenied) as missing:
        service.describe_dataset(principal("analyst"), "no_such_dataset")
    assert "does not exist or role" in str(forbidden.value)
    assert "does not exist or role" in str(missing.value)


def test_querying_forbidden_dataset_is_denied(service, principal):
    with pytest.raises(GuardrailViolation, match="not available to this role"):
        service.query_dataset(principal("analyst"), "SELECT * FROM esg_scores")
    entry = service.audit.read()[-1]
    assert (entry["decision"], entry["datasets"]) == ("deny", ["esg_scores"])


def test_denied_columns_are_hidden_from_schema_and_queries(service, principal):
    emea = principal("emea_analyst")
    described = service.describe_dataset(emea, "companies")
    names = {c["name"] for c in described["columns"]}
    assert "ir_contact_email" not in names
    assert described["hidden_columns"] == 2

    with pytest.raises(Exception, match="ir_contact_email"):
        service.query_dataset(emea, "SELECT ir_contact_email FROM companies")


def test_row_filter_restricts_rows(service, principal):
    emea = service.query_dataset(principal("emea_analyst"), "SELECT DISTINCT region FROM companies")
    assert emea["rows"] == [["EMEA"]]
    assert "companies" in emea["governance"]["row_filters"]

    steward = service.query_dataset(principal("data_steward"), "SELECT DISTINCT region FROM companies")
    assert len(steward["rows"]) > 1


def test_row_filter_applies_through_joins(service, principal):
    result = service.query_dataset(
        principal("emea_analyst"),
        "SELECT count(*) AS n, count(DISTINCT p.company_id) AS c FROM market_prices p",
    )
    raw = service.query_dataset(
        principal("data_steward"),
        "SELECT count(DISTINCT company_id) FROM companies WHERE region = 'EMEA'",
    )
    assert result["rows"][0][1] == raw["rows"][0][0]
