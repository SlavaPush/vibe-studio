#!/usr/bin/env -S uv run --no-project --quiet --python 3.12 --with psycopg[binary]>=3.3.6 python -B
import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from apps.qa.runner import agent, protocol, registry, research, sandbox, worker
from apps.qa.runner.attempt import run_attempt
from apps.qa.runner.catalog import SCENARIOS, publish_catalog
from apps.qa.runner.checks import Blocked


def load_operations(path: Path) -> tuple[list, list]:
    try:
        if path.stat().st_size > 65536:
            raise ValueError
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or not set(data) <= {"operations", "clarifications"} or "operations" not in data:
            raise ValueError
        operations, clarifications = data["operations"], data.get("clarifications", [])
        if not isinstance(operations, list) or not isinstance(clarifications, list) or len(clarifications) > 2:
            raise ValueError
        for sequence in (operations, *clarifications):
            if not isinstance(sequence, list) or not sequence:
                raise ValueError
            for op in sequence:
                if protocol.validate_message({"type": "operation", "id": 1, "op": op}):
                    raise ValueError
        return operations, list(clarifications)
    except (OSError, ValueError, RecursionError):
        raise Blocked("файл операций не найден или не соответствует протоколу") from None


def load_input(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        if path.stat().st_size > 65536:
            raise ValueError
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or not set(data) <= {"error", "rejection"} \
                or not all(isinstance(value, str) for value in data.values()):
            raise ValueError
        return data
    except (OSError, ValueError, RecursionError):
        raise Blocked("файл входных данных агента не найден или содержит лишние поля") from None


def connection_options(url: str | None, password: str | None) -> dict:
    options = dict(autocommit=True, connect_timeout=5)
    if password:
        return options | dict(host="127.0.0.1", port=5432, dbname="vibe", user="qa_runner", password=password)
    try:
        params = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        params = {}
    if params.get("sslmode") != "verify-full":
        raise Blocked("DATABASE_URL должна быть строкой подключения с sslmode=verify-full")
    if "6543" in str(params.get("port", "")).split(","):
        raise Blocked("DATABASE_URL: порт 6543 (transaction pooler) не сохраняет блокировки сеанса, укажите порт 5432")
    return options | dict(conninfo=url)


def main() -> int:
    parser = argparse.ArgumentParser(description="Исполнитель QA Studio", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("queue", help="выполнять запуски из очереди")
    commands.add_parser("recover", help="удалить оставшиеся объекты и отозвать пользователей")
    commands.add_parser("check", help="проверить каталог и замеры сред")
    catalog = commands.add_parser("catalog", allow_abbrev=False, help="записать каталог в базу QA")
    catalog.add_argument("--test-sha", required=True)
    explore = commands.add_parser("research", allow_abbrev=False, help="исследовать интерфейс для задачи")
    explore.add_argument("--task", required=True)
    explore.add_argument("--operations", required=True, type=Path)
    step = commands.add_parser("agent", allow_abbrev=False, help="запустить агента Playwright для задачи, платная операция")
    step.add_argument("kind", choices=agent.KINDS)
    step.add_argument("--task", required=True)
    step.add_argument("--run", help="запуск с ошибкой теста, только для healer")
    step.add_argument("--input", type=Path, help="файл JSON: error для healer, rejection для generator")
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
    url, password = os.environ.pop("DATABASE_URL", None), os.environ.pop("QA_RUNNER_PASSWORD", None)
    if bool(url) == bool(password):
        parser.error("нужна одна из переменных: QA_RUNNER_PASSWORD для локального стенда или DATABASE_URL")
    try:
        options = connection_options(url, password)
        with psycopg.connect(**options) as conn:
            registry.check_role(conn)
            if args.action in ("queue", "recover"):
                with psycopg.connect(**options) as browser:
                    worker.serve(conn, browser, shutdown, recover_only=args.action == "recover")
                return 0
            if args.action == "catalog":
                _, files = sandbox.find_image(args.test_sha)
                ids = publish_catalog(conn, args.test_sha, files)
                print(f"Каталог обновлён, сценариев: {len(ids)}" if ids
                      else "В commit тестов нет каталога, запись каталога удалена")
                return 0
            if args.action == "check":
                ready, lines = registry.readiness(conn, sandbox.ENVIRONMENTS)
                print("\n".join(lines))
                return 0 if ready else 1
            if args.action == "research":
                operations, clarifications = load_operations(args.operations)

                def clarify(info):
                    return clarifications.pop(0) if clarifications else None

                done = research.run(conn, args.task, operations, clarify, lock=lambda: worker.exclusive(conn))
                print(f"Исследование {done['id']}: {done['outcome'] or done['status']}")
                for reason in done["reasons"]:
                    print(f"  {reason}")
                record = done["result"]
                print(f"Операций: {len(record.get('operations', []))}, расхождений: {len(record.get('discrepancies', []))},"
                      f" уточнений: {len(record.get('clarifications', []))}")
                return 0 if done["outcome"] == "done" else 1
            if args.action == "agent":
                with worker.exclusive(conn):
                    agent.recover(conn)
                    done = agent.execute(conn, agent.begin(conn, args.task, args.kind, args.run, load_input(args.input)))
                row = conn.execute("SELECT turns, cost_usd FROM qa.agent_runs WHERE id = %s", (done["id"],)).fetchone()
                print(f"Агент {done['id']}: {done['outcome'] or done['status']}, ходов: {row[0]}, стоимость: {row[1]}",
                      file=sys.stderr)
                for text in (done["reason"], done["test_path"], done["summary"]):
                    if text:
                        print(text, file=sys.stderr)
                if text := done["plan_md"] or done["test"]:
                    print(text)
                return 0 if done["outcome"] in ("done", "unchanged") else 1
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
