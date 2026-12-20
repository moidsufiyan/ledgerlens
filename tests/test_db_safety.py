import os
from pathlib import Path

import psycopg
import pytest
from dotenv import load_dotenv

ANALYTICS_TABLES = (
    "analytics.customers",
    "analytics.subscriptions",
    "analytics.invoices",
    "analytics.cloud_usage_daily",
    "analytics.deployments",
)


@pytest.fixture(scope="module")
def readonly_url() -> str:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv(repo_root / ".env")
    url = os.getenv("DATABASE_URL_READONLY")
    if not url:
        raise RuntimeError("DATABASE_URL_READONLY is not set in .env")
    return url


def test_seeded_row_counts(readonly_url: str) -> None:
    total_rows = 0
    with psycopg.connect(readonly_url) as conn:
        with conn.cursor() as cur:
            for table in ANALYTICS_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                total_rows += cur.fetchone()[0]

    assert 45_000 <= total_rows <= 55_000, (
        f"Expected total analytics row count between 45,000 and 55,000, got {total_rows:,}"
    )


def test_readonly_can_select(readonly_url: str) -> None:
    with psycopg.connect(readonly_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM analytics.invoices")
            count = cur.fetchone()[0]

    assert count > 0


def test_readonly_blocks_writes(readonly_url: str) -> None:
    with psycopg.connect(readonly_url) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("DELETE FROM analytics.invoices")
            conn.rollback()

            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("DROP TABLE analytics.invoices")
            conn.rollback()


def test_readonly_statement_timeout(readonly_url: str) -> None:
    with psycopg.connect(readonly_url) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.QueryCanceled):
                cur.execute("SELECT pg_sleep(6)")
