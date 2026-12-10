import pytest

from governed_mcp.guardrails import GuardrailViolation, validate_query
from governed_mcp.policy import AccessDenied

ALLOWED = {"companies", "market_prices"}


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE companies",
        "DELETE FROM companies",
        "UPDATE companies SET name = 'x'",
        "INSERT INTO companies VALUES ('x')",
        "CREATE TABLE evil AS SELECT * FROM companies",
        "SELECT * INTO evil FROM companies",
        "COPY companies TO 'out.csv'",
        "ATTACH 'other.duckdb' AS other",
        "PRAGMA show_tables",
        "SET enable_external_access = true",
        "INSTALL httpfs",
        "CALL duckdb_tables()",
    ],
)
def test_write_and_admin_statements_are_rejected(sql):
    with pytest.raises(GuardrailViolation):
        validate_query(sql, ALLOWED)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM companies; DROP TABLE companies",
        "SELECT * FROM companies WHERE ticker = '' ; DELETE FROM companies; --'",
        "SELECT 1; SELECT 2",
    ],
)
def test_stacked_queries_injection_is_rejected(sql):
    with pytest.raises(GuardrailViolation, match=r"exactly one statement|forbidden|parse"):
        validate_query(sql, ALLOWED)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('C:/secrets.csv')",
        "SELECT * FROM 'data/warehouse.duckdb'",
        "SELECT * FROM src.esg_scores",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM esg_scores",
        "SELECT * FROM companies c JOIN esg_scores e USING (company_id)",
        "SELECT * FROM companies WHERE company_id IN (SELECT company_id FROM esg_scores)",
        "SELECT 42",
    ],
)
def test_only_allow_listed_plain_datasets(sql):
    with pytest.raises(GuardrailViolation):
        validate_query(sql, ALLOWED)


def test_valid_queries_report_touched_datasets():
    q = validate_query(
        "WITH px AS (SELECT * FROM market_prices) SELECT c.ticker, max(px.close) "
        "FROM companies c JOIN px USING (company_id) GROUP BY 1;",
        ALLOWED,
    )
    assert q.datasets == {"companies", "market_prices"}
    assert not q.sql.endswith(";")


def test_oversized_query_is_rejected():
    with pytest.raises(GuardrailViolation, match="exceeds"):
        validate_query("SELECT * FROM companies WHERE " + " OR ".join(["1=1"] * 2000), ALLOWED, max_length=4000)


def test_parameters_are_bound_not_interpolated(service, principal):
    injection = "x' OR '1'='1"
    result = service.query_dataset(principal("analyst"), "SELECT * FROM companies WHERE ticker = ?", [injection])
    assert result["row_count"] == 0


def test_max_rows_is_enforced(service, principal):
    service.policies.guardrails.max_rows = 7
    result = service.query_dataset(principal("analyst"), "SELECT * FROM market_prices", max_rows=1000)
    assert result["row_count"] == 7
    assert result["truncated"] is True
    assert result["governance"]["max_rows"] == 7


def test_slow_query_times_out(service, principal):
    service.policies.guardrails.timeout_seconds = 0.2
    slow = (
        "SELECT count(*) FROM market_prices a, market_prices b, market_prices c, market_prices d "
        "WHERE a.close + b.close + c.close + d.close > 0"
    )
    with pytest.raises(GuardrailViolation, match="timeout"):
        service.query_dataset(principal("data_steward"), slow)


def test_external_access_disabled_at_runtime(service, principal):
    # Even if a file read slipped past the parser, the engine has external access disabled.
    con = service.engine.governed_connection(principal("analyst"))
    with pytest.raises(Exception, match=r"(?i)disabled|permission"):
        con.execute("SELECT * FROM read_csv('pyproject.toml')")
    con.close()


def test_query_denial_is_access_or_guardrail_error(service, principal):
    with pytest.raises((AccessDenied, GuardrailViolation)):
        service.query_dataset(principal("analyst"), "DROP TABLE companies")
