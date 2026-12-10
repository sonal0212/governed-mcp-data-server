import shutil

import duckdb

from governed_mcp.engine import QueryEngine


def test_fresh_dataset_passes(service, principal):
    report = service.check_quality(principal("analyst"), "market_prices")
    assert report["status"] == "pass", report
    assert report["checks"]["freshness"]["status"] == "pass"
    assert report["checks"]["schema_drift"]["status"] == "pass"


def test_stale_dataset_fails_freshness(service, principal):
    report = service.check_quality(principal("esg_researcher"), "esg_scores")
    assert report["checks"]["freshness"]["status"] == "fail"
    assert report["checks"]["freshness"]["age_hours"] > report["checks"]["freshness"]["sla_hours"]
    assert "freshness" in report["failed"]


def test_null_rate_threshold(service, principal):
    report = service.check_quality(principal("analyst"), "fundamentals")
    nulls = report["checks"]["null_rates"]
    assert nulls["null_rates"]["company_id"] == 0.0
    assert nulls["null_rates"]["total_debt"] <= 0.1
    assert nulls["status"] == "pass"


def test_schema_drift_is_detected(service, principal, warehouse, tmp_path):
    drifted = tmp_path / "drifted.duckdb"
    shutil.copy(warehouse, drifted)
    con = duckdb.connect(str(drifted))
    con.execute("ALTER TABLE market_prices ADD COLUMN vwap DOUBLE")
    con.execute("ALTER TABLE market_prices DROP COLUMN volume")
    con.execute("ALTER TABLE market_prices ALTER COLUMN close TYPE VARCHAR")
    con.close()

    service.engine = QueryEngine(drifted, service.catalog)
    drift = service.check_quality(principal("analyst"), "market_prices")["checks"]["schema_drift"]
    assert drift["status"] == "fail"
    assert drift["missing_columns"] == ["volume"]
    assert drift["unexpected_columns"] == ["vwap"]
    assert drift["type_changes"] == {"close": {"expected": "DOUBLE", "actual": "VARCHAR"}}
