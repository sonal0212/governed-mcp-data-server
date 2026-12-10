import re

import pytest

from governed_mcp.policy import mask_expression


@pytest.mark.parametrize(
    ("strategy", "value", "expected"),
    [
        ("email", "jane.doe@acme.example.com", "j***@acme.example.com"),
        ("phone", "+1 555 0142 7781", "***-7781"),
        ("redact", "anything", "[REDACTED]"),
    ],
)
def test_mask_expressions(strategy, value, expected):
    import duckdb

    con = duckdb.connect()
    con.execute("CREATE TABLE t (v VARCHAR)")
    con.execute("INSERT INTO t VALUES (?), (NULL)", [value])
    rows = con.execute(f"SELECT {mask_expression('v', strategy)} FROM t").fetchall()
    assert rows == [(expected,), (None,)]


def test_hash_mask_is_stable_pseudonym():
    import duckdb

    con = duckdb.connect()
    expr = mask_expression("v", "hash")
    a, b = (con.execute(f"SELECT {expr} FROM (SELECT ? AS v)", [x]).fetchone()[0] for x in ("LEI123", "LEI123"))
    assert a == b and re.fullmatch(r"h_[0-9a-f]{12}", a)


def test_analyst_sees_pii_masked(service, principal):
    result = service.query_dataset(
        principal("analyst"), "SELECT ir_contact_email, ir_contact_phone, lei FROM companies LIMIT 5"
    )
    for email, phone, lei in result["rows"]:
        assert re.fullmatch(r".\*\*\*@.+", email)
        assert re.fullmatch(r"\*\*\*-\d{4}", phone)
        assert lei.startswith("h_")
    assert set(result["governance"]["masked_columns"]["companies"]) == {"ir_contact_email", "ir_contact_phone", "lei"}


def test_steward_sees_clear_values(service, principal):
    result = service.query_dataset(principal("data_steward"), "SELECT ir_contact_email, lei FROM companies LIMIT 3")
    for email, lei in result["rows"]:
        assert "***" not in email
        assert len(lei) == 20
    assert result["governance"]["masked_columns"] == {}


def test_unmask_is_per_classification(service, principal):
    # esg_researcher unmasks 'confidential' (scores) but not 'pii' (analyst email)
    result = service.query_dataset(
        principal("esg_researcher"), "SELECT esg_score, analyst_email FROM esg_scores LIMIT 3"
    )
    for score, email in result["rows"]:
        assert isinstance(score, float)
        assert "***@" in email


def test_masking_cannot_be_bypassed_by_filtering_on_raw_values(service, principal, warehouse):
    import duckdb

    con = duckdb.connect(str(warehouse), read_only=True)
    real_email = con.execute("SELECT ir_contact_email FROM companies LIMIT 1").fetchone()[0]
    con.close()
    result = service.query_dataset(
        principal("analyst"), "SELECT count(*) FROM companies WHERE ir_contact_email = ?", [real_email]
    )
    assert result["rows"] == [[0]]


def test_describe_reports_masking(service, principal):
    cols = {c["name"]: c["access"] for c in service.describe_dataset(principal("analyst"), "companies")["columns"]}
    assert cols["ir_contact_email"] == "masked:email"
    assert cols["lei"] == "masked:hash"
    assert cols["ticker"] == "clear"
