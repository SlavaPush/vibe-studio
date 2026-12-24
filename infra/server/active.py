import sqlite3
import sys
from pathlib import Path

FACTORY = {
    "задачи": "SELECT id, status FROM tasks WHERE status IN ('developing', 'reviewing', 'deploying')",
    "операции": "SELECT id, kind || ' ' || status FROM operations WHERE status IN ('started', 'unknown')",
    "выпуски stage": "SELECT id, status FROM release_candidates WHERE status IN ('deploying', 'verifying', 'rolling_back')",
    "выпуски prod": "SELECT id, status FROM prod_releases WHERE status IN ('deploying', 'verifying', 'rolling_back')",
}


def main():
    if not Path(sys.argv[1]).exists():
        return 0
    conn = sqlite3.connect(sys.argv[1], timeout=30)
    found = False
    for name, query in FACTORY.items():
        for row in conn.execute(query):
            found = True
            print(f"{name}: {row[0]}, {row[1]}")
    return 3 if found else 0


if __name__ == "__main__":
    sys.exit(main())
