"""Generate a deterministic, fully synthetic DuckDB warehouse for the demo catalog.

No real companies, people or prices: names, identifiers and contacts are made up,
prices follow a seeded random walk. ESG scores are deliberately left stale so the
freshness check has something to report.

    python -m governed_mcp.seed --db data/warehouse.duckdb
"""

from __future__ import annotations

import argparse
import random
import string
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import duckdb

PREFIXES = [
    "Northwind",
    "Bluestone",
    "Harbor",
    "Silverline",
    "Crestview",
    "Ironbridge",
    "Lumen",
    "Meridian",
    "Oakridge",
    "Pinnacle",
    "Quarry",
    "Redwood",
    "Summit",
    "Tidewater",
    "Vantage",
]
SUFFIXES = ["Holdings", "Industries", "Capital", "Systems", "Energy", "Pharma"]
SECTORS = {
    "Holdings": "Financials",
    "Industries": "Industrials",
    "Capital": "Financials",
    "Systems": "Technology",
    "Energy": "Energy",
    "Pharma": "Health Care",
}
COUNTRIES = {"AMER": ["US", "CA", "BR"], "EMEA": ["GB", "DE", "FR", "NL", "CH"], "APAC": ["JP", "SG", "AU", "IN"]}
FIRST = ["Ava", "Ben", "Chloe", "Dev", "Elena", "Farah", "Gus", "Hana", "Ivan", "Jae"]
LAST = ["Archer", "Bello", "Chen", "Dubois", "Eze", "Fischer", "Gupta", "Haas", "Ito", "Jensen"]

DDL = """
CREATE TABLE companies (company_id VARCHAR, ticker VARCHAR, name VARCHAR, sector VARCHAR, country VARCHAR,
    region VARCHAR, lei VARCHAR, ir_contact_email VARCHAR, ir_contact_phone VARCHAR, updated_at TIMESTAMP);
CREATE TABLE fundamentals (company_id VARCHAR, fiscal_period DATE, revenue DOUBLE, net_income DOUBLE,
    eps DOUBLE, total_debt DOUBLE, shares_outstanding DOUBLE, reported_at TIMESTAMP);
CREATE TABLE market_prices (company_id VARCHAR, trade_date DATE, open DOUBLE, high DOUBLE, low DOUBLE,
    close DOUBLE, volume BIGINT);
CREATE TABLE esg_scores (company_id VARCHAR, as_of_date DATE, environmental DOUBLE, social DOUBLE,
    governance DOUBLE, esg_score DOUBLE, analyst_email VARCHAR);
"""

VALUATION_SQL = """
CREATE TABLE valuation_snapshot AS
WITH last_px AS (
    SELECT company_id, arg_max(close, trade_date) AS close, max(trade_date) AS as_of_date
    FROM market_prices GROUP BY company_id
), ranked AS (
    SELECT *, row_number() OVER (PARTITION BY company_id ORDER BY fiscal_period DESC) AS rn
    FROM fundamentals
), ttm AS (
    SELECT company_id, sum(revenue) AS revenue, sum(net_income) AS net_income,
           max(total_debt) FILTER (WHERE rn = 1) AS total_debt,
           max(shares_outstanding) FILTER (WHERE rn = 1) AS shares
    FROM ranked WHERE rn <= 4 GROUP BY company_id
)
SELECT p.company_id, p.as_of_date, p.close,
       round(p.close * t.shares, 2) AS market_cap,
       round(CASE WHEN t.net_income > 0 THEN p.close * t.shares / t.net_income END, 2) AS pe_ratio,
       round(t.total_debt / t.revenue, 3) AS debt_to_revenue
FROM last_px p JOIN ttm t USING (company_id)
ORDER BY p.company_id
"""


def _bulk_insert(con: duckdb.DuckDBPyConnection, table: str, rows: list[tuple]) -> None:
    """Insert rows column-wise via list parameters (much faster than executemany)."""
    columns = [list(col) for col in zip(*rows, strict=True)]
    con.execute(f"INSERT INTO {table} SELECT {', '.join('unnest(?)' for _ in columns)}", columns)


def _business_days(end: date, n: int) -> list[date]:
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def _quarter_ends(before: date, n: int) -> list[date]:
    ends, year, q = [], before.year, (before.month - 1) // 3
    while len(ends) < n:
        if q == 0:
            year, q = year - 1, 4
        month = q * 3
        end = (date(year, month % 12 + 1, 1) if month < 12 else date(year + 1, 1, 1)) - timedelta(days=1)
        ends.append(end)
        q -= 1
    return sorted(ends)


def seed(
    db_path: str | Path, as_of: date | None = None, n_companies: int = 30, n_days: int = 120, seed_value: int = 42
) -> Path:
    rng = random.Random(seed_value)
    as_of = as_of or datetime.now(UTC).date()
    stamp = datetime.combine(as_of, time(6, 0))
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    companies, fundamentals, prices, esg = [], [], [], []
    names = rng.sample([f"{p} {s}" for p in PREFIXES for s in SUFFIXES], n_companies)
    trade_days = _business_days(as_of, n_days)
    quarters = _quarter_ends(as_of - timedelta(days=45), 8)

    for i, name in enumerate(names, start=1):
        cid = f"C{i:04d}"
        region = rng.choice(list(COUNTRIES))
        slug = name.split()[0].lower()
        contact = f"{rng.choice(FIRST).lower()}.{rng.choice(LAST).lower()}"
        companies.append(
            (
                cid,
                (name.split()[0][:3] + name.split()[1][0]).upper(),
                f"{name} (Synthetic)",
                SECTORS[name.split()[1]],
                rng.choice(COUNTRIES[region]),
                region,
                "".join(rng.choices(string.ascii_uppercase + string.digits, k=20)),
                f"{contact}@{slug}.example.com",
                f"+1 555 01{rng.randint(10, 99)} {rng.randint(1000, 9999)}",
                stamp - timedelta(days=rng.randint(0, 5)),
            )
        )

        shares = rng.uniform(50, 2000)
        revenue = rng.uniform(200, 20000)
        margin = rng.uniform(-0.05, 0.25)
        for q in quarters:
            revenue *= rng.uniform(0.95, 1.08)
            net = revenue * (margin + rng.uniform(-0.03, 0.03))
            debt = None if rng.random() < 0.03 else round(revenue * rng.uniform(0.2, 3.0), 2)
            reported = datetime.combine(q + timedelta(days=rng.randint(25, 40)), time(21, 0))
            fundamentals.append(
                (cid, q, round(revenue, 2), round(net, 2), round(net / shares, 4), debt, round(shares, 2), reported)
            )

        price = rng.uniform(10, 400)
        for d in trade_days:
            open_ = price
            price = max(1.0, price * (1 + rng.gauss(0.0003, 0.018)))
            high = max(open_, price) * (1 + abs(rng.gauss(0, 0.006)))
            low = min(open_, price) * (1 - abs(rng.gauss(0, 0.006)))
            prices.append(
                (
                    cid,
                    d,
                    round(open_, 2),
                    round(high, 2),
                    round(low, 2),
                    round(price, 2),
                    rng.randint(100_000, 20_000_000),
                )
            )

        for months_back in (3, 2, 1):  # monthly scores, last one ~45 days old: stale by design
            e, s, g = (round(rng.uniform(20, 95), 1) for _ in range(3))
            esg.append(
                (
                    cid,
                    as_of - timedelta(days=15 + 30 * months_back),
                    e,
                    s,
                    g,
                    round((e + s + g) / 3, 1),
                    f"{rng.choice(FIRST).lower()}@esg-research.example.com",
                )
            )

    con = duckdb.connect(str(path))
    try:
        con.execute(DDL)
        for table, rows in [
            ("companies", companies),
            ("fundamentals", fundamentals),
            ("market_prices", prices),
            ("esg_scores", esg),
        ]:
            _bulk_insert(con, table, rows)
        con.execute(VALUATION_SQL)
    finally:
        con.close()
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the synthetic warehouse")
    parser.add_argument("--db", default="data/warehouse.duckdb")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None, help="reference date (default: today)")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    path = seed(args.db, as_of=args.as_of, seed_value=args.seed)
    con = duckdb.connect(str(path), read_only=True)
    for (table,) in con.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall():
        (count,) = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()
        print(f"{table:<20} {count:>6} rows")
    con.close()
    print(f"seeded {path}")


if __name__ == "__main__":
    main()
