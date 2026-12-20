import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    load_dotenv(repo_root / ".env")

    database_url = os.getenv("DATABASE_URL_ADMIN")
    if not database_url:
        raise RuntimeError("DATABASE_URL_ADMIN is not set in .env")

    sql_path = repo_root / "db" / "init.sql"
    sql_script = sql_path.read_text(encoding="utf-8")

    with psycopg.connect(database_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql_script)
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'analytics'
                  AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """
            )
            tables = [row[0] for row in cur.fetchall()]

    print("Tables in schema 'analytics':")
    for table in tables:
        print(f"  - {table}")


if __name__ == "__main__":
    main()
