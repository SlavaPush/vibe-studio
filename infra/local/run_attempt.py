#!/usr/bin/env -S uv run --no-project --quiet --python 3.12 --with psycopg[binary]>=3.3.6 python -B
import argparse
import os
import signal
import sys
import threading
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from apps.qa.runner import registry, sandbox, worker
from apps.qa.runner.attempt import run_attempt
from apps.qa.runner.catalog import SCENARIOS, publish_catalog
from apps.qa.runner.checks import Blocked


def main() -> int:
    parser = argparse.ArgumentParser(description="Исполнитель QA Studio", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("queue", help="выполнять запуски из очереди")
    commands.add_parser("recover", help="удалить оставшиеся объекты и отозвать пользователей")
    catalog = commands.add_parser("catalog", allow_abbrev=False, help="записать каталог в базу QA")
    catalog.add_argument("--test-sha", required=True)
    for environment in sandbox.ENVIRONMENTS:
        command = commands.add_parser(environment, allow_abbrev=False, help="выполнить одну попытку")
        command.add_argument("--test-sha", required=True)
        command.add_argument("--scenario", choices=SCENARIOS, default="smoke")
        command.add_argument("--users", type=int, choices=(0, 1, 2), default=0)
        command.add_argument("--chat-sha")
    args = parser.parse_args()
    shutdown = threading.Event()

    def stop(*_):
        shutdown.set()
        sandbox.stop.set()

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)
    if not os.environ.get("QA_RUNNER_PASSWORD"):
        parser.error("не задана переменная QA_RUNNER_PASSWORD")
    options = dict(
        host="127.0.0.1", port=5432, dbname="vibe", user="qa_runner",
        password=os.environ.pop("QA_RUNNER_PASSWORD"), autocommit=True, connect_timeout=5,
    )
    try:
        with psycopg.connect(**options) as conn:
            if args.action in ("queue", "recover"):
                with psycopg.connect(**options) as browser:
                    worker.serve(conn, browser, shutdown, recover_only=args.action == "recover")
                return 0
            if args.action == "catalog":
                _, files = sandbox.find_image(args.test_sha)
                publish_catalog(conn, args.test_sha, files)
                print("Каталог обновлён")
                return 0
            target, _ = registry.current(conn, args.action)
            if args.chat_sha is not None and target["commit_sha"] != args.chat_sha:
                raise Blocked("ожидаемый SHA не совпадает с реестром")
            with worker.exclusive(conn):
                attempt, directory = run_attempt(
                    conn, target=target, test_sha=args.test_sha, scenario_id=args.scenario, user_count=args.users,
                )
    except Blocked as error:
        print(error, file=sys.stderr)
        return 1
    except psycopg.Error as error:
        print(f"Ошибка PostgreSQL ({error.sqlstate or 'нет соединения'})", file=sys.stderr)
        return 1
    print(f"Итог: {attempt['result']}")
    for reason in attempt["reasons"]:
        print(f"  {reason['result']}: {reason['reason']}")
    print(f"Файлы: {directory}")
    if sandbox.stop.is_set():
        return 130
    return 0 if attempt["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
