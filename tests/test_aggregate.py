"""Column detection, filtering and per-day aggregation."""

from __future__ import annotations

from datetime import date

from app import aggregate as agg


def rows():
    return [
        {"date": "2026-07-01", "organization": "acme", "user": "ana", "model": "gpt", "ai_credits": "10.5"},
        {"date": "2026-07-01", "organization": "acme", "user": "bob", "model": "gpt", "ai_credits": "4"},
        {"date": "2026-07-02", "organization": "beta", "user": "ana", "model": "claude", "ai_credits": "2.25"},
    ]


def test_to_number_handles_currency_and_separators():
    assert agg.to_number("1,234.5") == 1234.5
    assert agg.to_number("$12") == 12.0
    assert agg.to_number("(3)") == -3.0
    assert agg.to_number("abc") is None
    assert agg.to_number("") is None


def test_to_date_handles_formats():
    assert agg.to_date("2026-07-01") == date(2026, 7, 1)
    assert agg.to_date("2026-07-01T10:11:12Z") == date(2026, 7, 1)
    assert agg.to_date("07/01/2026") == date(2026, 7, 1)
    assert agg.to_date("") is None
    assert agg.to_date("not a date") is None


def test_detect_schema_finds_columns():
    schema = agg.detect_schema(rows())
    assert schema.date_column == "date"
    assert schema.credit_column == "ai_credits"
    assert schema.user_column == "user"
    assert "organization" in schema.dimensions
    assert "model" in schema.dimensions
    assert "ai_credits" in schema.measures


def test_detect_schema_ignores_internal_keys():
    data = [{"__date": "2026-07-01", "org": "acme", "credits": 1}]
    schema = agg.detect_schema(data)
    assert "__date" not in schema.headers
    assert schema.date_column is None


def test_aggregate_per_day_totals():
    schema = agg.detect_schema(rows())
    out = agg.aggregate(rows(), schema)
    assert [d["date"] for d in out["days"]] == ["2026-07-01", "2026-07-02"]
    assert out["days"][0]["credits"] == 14.5
    assert out["days"][0]["unique_users"] == 2
    assert out["totals"]["credits"] == 16.75
    assert out["totals"]["unique_users"] == 2


def test_aggregate_group_by_and_filters():
    schema = agg.detect_schema(rows())
    out = agg.aggregate(rows(), schema, group_by=["organization"])
    assert {tuple(g["key"].values())[0] for g in out["groups"]} == {"acme", "beta"}
    assert out["groups"][0]["credits"] == 14.5  # sorted by credits desc

    filtered = agg.aggregate(rows(), schema, filters={"organization": "beta"})
    assert filtered["row_count"] == 1
    assert filtered["totals"]["credits"] == 2.25
    assert filtered["filtered_out"] == 2


def test_aggregate_uses_fallback_date_when_undated():
    data = [{"org": "acme", "credits": 3}]
    schema = agg.detect_schema(data)
    out = agg.aggregate(data, schema, fallback_date="2026-07-05")
    assert out["days"][0]["date"] == "2026-07-05"
    assert out["undated_rows"] == 1


def test_aggregate_uses_internal_date_key():
    data = [{"__date": "2026-07-09", "org": "acme", "credits": 3}]
    schema = agg.detect_schema(data)
    out = agg.aggregate(data, schema)
    assert out["days"][0]["date"] == "2026-07-09"


def test_days_to_csv_roundtrip():
    schema = agg.detect_schema(rows())
    out = agg.aggregate(rows(), schema, group_by=["organization"])
    csv_text = agg.days_to_csv(out)
    header = csv_text.splitlines()[0]
    assert header.startswith("date,organization,credits,rows,unique_users")
    assert "2026-07-01,acme" in csv_text


def test_rows_to_csv():
    csv_text = agg.rows_to_csv(rows(), ["date", "organization", "ai_credits"])
    assert csv_text.splitlines()[0] == "date,organization,ai_credits"
    assert len(csv_text.strip().splitlines()) == 4


def test_distinct_values():
    values = agg.distinct_values(rows(), ["organization", "model"])
    assert values["organization"] == ["acme", "beta"]
    assert values["model"] == ["claude", "gpt"]
