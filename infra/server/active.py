import os
import sqlite3
import sys
from pathlib import Path

FACTORY = {
    "задачи": "SELECT id, status FROM tasks WHERE status IN ('developing', 'reviewing', 'deploying')",
    "операции": "SELECT id, kind || ' ' || status FROM operations WHERE status IN ('started', 'unknown')",
    "выпуски stage": "SELECT id, status FROM release_candidates WHERE status IN ('deploying', 'verifying', 'rolling_back')",
    "выпуски prod": "SELECT id, status FROM prod_releases WHERE status IN ('deploying', 'verifying', 'rolling_back')",
}
QA = {
    "задачи": "SELECT id, status FROM qa.tasks WHERE status IN ('planning', 'generating')",
    "запуски": "SELECT id, status FROM qa.runs WHERE status IN ('queued', 'waiting_environment', 'running')",
    "исследования": "SELECT id, status FROM qa.researches WHERE status IN ('waiting', 'running')",
    "агенты": "SELECT id, status FROM qa.agent_runs WHERE status IN ('waiting', 'running')",
    "вызовы моделей": "SELECT id, state FROM qa.model_calls WHERE state IN ('reserved', 'sent', 'unknown')",
    "публикации": "SELECT id, status FROM qa.publications WHERE status IN ('requested', 'unknown')",
}


def active(conn, queries):
    found = False
    for name, query in queries.items():
        for row in conn.execute(query):
            found = True
            print(f"{name}: {row[0]}, {row[1]}")
    return found


def main():
    if len(sys.argv) == 2:
        if not Path(sys.argv[1]).exists():
            return 0
        conn = sqlite3.connect(sys.argv[1], timeout=30)
        return 3 if active(conn, FACTORY) else 0
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
        return 3 if active(conn, QA) else 0


if __name__ == "__main__":
    sys.exit(main())
