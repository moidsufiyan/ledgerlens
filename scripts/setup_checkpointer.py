"""Initialize LangGraph's PostgreSQL checkpoint schema (safe to rerun)."""
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv
from langgraph.checkpoint.postgres import PostgresSaver


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    url = os.environ.get('DATABASE_URL_ADMIN')
    if not url:
        raise SystemExit('DATABASE_URL_ADMIN is missing from .env')
    # Synchronous saver: no Windows asyncio event-loop workaround is needed.
    # Autocommit is required by setup migrations; dict_row by the saver.
    with psycopg.connect(url, autocommit=True, row_factory=dict_row, prepare_threshold=0) as conn:
        PostgresSaver(conn).setup()
    print('LangGraph PostgreSQL checkpoint tables initialized.')


if __name__ == '__main__':
    main()
