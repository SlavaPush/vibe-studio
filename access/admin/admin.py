#!/usr/bin/env -S uv run --quiet --script --locked
# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg[binary]>=3.3.6"]
# ///
import argparse
import http.client
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from datetime import timezone
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from access import passwords

ENV_FILE = Path(__file__).resolve().parent / ".env"
SETTING = "REGISTRY_ADMIN_URL"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOCAL_ADDRESSES = {None, "127.0.0.1", "::1"}
URL_PATTERN = r"https://[a-z0-9.-]+(:[0-9]{1,5})?"
SHA_PATTERN = r"[0-9a-f]{40}"
QUERIES = {
    "list": "SELECT * FROM access.admin_list()",
    "create": "SELECT access.admin_create(%s, %s, %s)",
    "reset": "SELECT access.admin_reset(%s, %s)",
    "set_state": "SELECT access.admin_set_state(%s, %s)",
    "log": "SELECT * FROM access.admin_log(%s, %s, %s)",
    "paid": "SELECT access.paid_operations_allowed()",
    "set_paid": "SELECT access.admin_set_paid(%s)",
    "current": "SELECT * FROM environments.current() ORDER BY environment",
    "register": "SELECT environments.register(%s, %s, %s, %s, 'register', NULL)",
}
OUTCOMES = {
    "not_found": (3, "Участник {login} не найден."),
    "invalid_state": (4, "Действие недопустимо в текущем состоянии участника {login}. Состояние покажет команда list."),
}
STATE_DONE = {
    "suspend": "Доступ участника {login} приостановлен.",
    "resume": "Доступ участника {login} возобновлён. Участнику нужно войти заново.",
    "revoke": "Доступ участника {login} отозван навсегда.",
}


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def say(message):
    print(message, file=sys.stderr, flush=True)


def read_setting():
    value = os.environ.get(SETTING)
    if value is None and ENV_FILE.exists():
        try:
            lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError):
            raise Fail(8, f"Не удалось прочитать файл {ENV_FILE}.") from None
        for line in lines:
            name, separator, rest = line.partition("=")
            if separator and name.strip() == SETTING:
                value = rest.strip()
    if not value:
        raise Fail(8, f"Не задана строка подключения {SETTING}. Создайте файл {ENV_FILE} по образцу .env.example.")
    return value


def connection_params(url):
    try:
        params = conninfo_to_dict(url)
    except psycopg.Error:
        raise Fail(8, f"Строка подключения {SETTING} неверна.") from None
    if "service" in params or not params.get("host"):
        raise Fail(8, f"Строка подключения {SETTING} должна задавать host и не может ссылаться на service.")
    host, hostaddr = params["host"], params.get("hostaddr")
    local = host in LOCAL_HOSTS and hostaddr in LOCAL_ADDRESSES
    if not re.fullmatch("registry_admin" if local else r"registry_admin(\.[a-z0-9]+)?", params.get("user", "")):
        raise Fail(8, f"Строка подключения {SETTING} должна задавать роль registry_admin.")
    if local:
        params["hostaddr"] = hostaddr or ("::1" if host == "::1" else "127.0.0.1")
        params["sslmode"] = "disable"
    else:
        if params.get("sslmode", "verify-full") != "verify-full":
            raise Fail(8, "Для внешней базы допускается только sslmode=verify-full.")
        params["sslmode"] = "verify-full"
        params["gssencmode"] = "disable"
        params.setdefault("sslrootcert", "system")
    params.setdefault("connect_timeout", "10")
    params["application_name"] = "vibe-admin"
    return params, local


def connect():
    for name in [name for name in os.environ if name.startswith("PG")]:
        del os.environ[name]
    params, local = connection_params(read_setting())
    say(f"База: локальная, {params['hostaddr']}" if local else "База: внешняя, TLS с проверкой сертификата")
    try:
        return psycopg.connect(autocommit=True, **params)
    except psycopg.Error:
        raise Fail(
            8, "Не удалось подключиться к базе. Проверьте, что база запущена, адрес, пароль роли и сертификат."
        ) from None


def call(conn, name, *params, check=None):
    try:
        return conn.execute(QUERIES[name], params).fetchall()
    except psycopg.OperationalError as error:
        if name == "register" and error.sqlstate == "55006":
            raise Fail(4, "Фабрика ожидает или удерживает доступ к stage. Дождитесь завершения выпуска или отката.") from None
        if check:
            raise Fail(
                8, f"Соединение с базой прервано. Результат неизвестен. Проверьте его командой {check} до повтора."
            ) from None
        raise Fail(8, "Соединение с базой прервано.") from None
    except psycopg.Error as error:
        if error.sqlstate == "23505":
            raise Fail(5, "Логин занят. Логин уникален навсегда, в том числе после revoke.") from None
        if error.sqlstate == "22023":
            raise Fail(2, "База отклонила аргументы: проверьте логин и имя, имя от 1 до 64 символов.") from None
        if error.sqlstate == "42501":
            raise Fail(8, "Роли из строки подключения функция недоступна. Нужна роль registry_admin.") from None
        raise Fail(1, f"Ошибка базы, код {error.sqlstate}.") from None


def show(value):
    if value is None:
        return "—"
    if hasattr(value, "astimezone"):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def table(headers, rows):
    cells = [headers, *([show(value) for value in row] for row in rows)]
    widths = [max(len(row[index]) for row in cells) for index in range(len(headers))]
    for row in cells:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
    if not rows:
        say("Записей нет.")


def login_of(value):
    login = passwords.normalize_login(value)
    if not login:
        raise Fail(
            2, "Логин не подходит: от 3 до 32 символов a-z, 0-9, точка, дефис, подчёркивание, первый буква или цифра."
        )
    return login


def require_terminal(args):
    if not args.allow_redirect and not sys.stdout.isatty():
        raise Fail(
            9,
            "Вывод не в терминал. Пароль не создан, запись не изменена."
            " Чтобы передать пароль программе, добавьте --allow-redirect.",
        )


def show_password(password, login):
    try:
        print(password, flush=True)
    except OSError:
        raise Fail(1, f"Запись изменена, но пароль не выведен. Выполните reset {login}.") from None
    say("Пароль показан один раз и нигде не сохранён. Передайте его участнику вне приложения.")


def command_list(args):
    with connect() as conn:
        rows = call(conn, "list")
    table(["логин", "имя", "состояние", "создана", "chat stage", "chat demo-a", "factory", "qa"], rows)


def command_create(args):
    login = login_of(args.login)
    if login.startswith("test-"):
        raise Fail(2, "Логин участника не может начинаться с test-.")
    require_terminal(args)
    password = passwords.generate_password()
    with connect() as conn:
        call(conn, "create", login, args.name, passwords.hash_password(password), check="list")
    say(f"Участник {login} создан.")
    show_password(password, login)


def command_reset(args):
    login = login_of(args.login)
    require_terminal(args)
    password = passwords.generate_password()
    with connect() as conn:
        [(result,)] = call(conn, "reset", login, passwords.hash_password(password), check="log " + login)
    outcome(result, login)
    say(f"Пароль участника {login} заменён, прежние сеансы закрыты.")
    show_password(password, login)


def outcome(result, login):
    if result in OUTCOMES:
        code, message = OUTCOMES[result]
        raise Fail(code, message.format(login=login))


def command_state(args):
    login = login_of(args.login)
    if args.command == "revoke":
        say(f"Отзыв необратим: участник {login} больше не войдёт, логин останется занятым.")
        print("Повторите логин: ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline() if sys.stdin else ""
        if answer.strip() != login:
            raise Fail(6, "Логин не совпал. Доступ не отозван.")
    with connect() as conn:
        [(result,)] = call(conn, "set_state", login, args.command, check="log " + login)
    outcome(result, login)
    say(STATE_DONE[args.command].format(login=login))


def command_log(args):
    login = login_of(args.login) if args.login is not None else None
    with connect() as conn:
        rows = call(conn, "log", login, args.tests, args.limit)
    table(["номер", "время UTC", "приложение", "среда", "событие", "логин", "результат", "причина"], rows)


def command_paid(args):
    with connect() as conn:
        if args.action is None:
            [(allowed,)] = call(conn, "paid")
            print("Платные операции разрешены." if allowed else "Платные операции остановлены.")
            return
        [(changed,)] = call(conn, "set_paid", args.action == "allow", check="paid")
    state = "разрешены" if args.action == "allow" else "остановлены"
    say(f"Платные операции {state}." if changed else f"Платные операции уже были {state}.")


def fetch_commit(url, ca_file):
    context = ssl.create_default_context()
    if ca_file:
        try:
            context.load_verify_locations(cafile=ca_file)
        except (OSError, ValueError):
            raise Fail(2, f"Не удалось прочитать сертификат {ca_file}.") from None
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context), NoRedirect
    )
    try:
        with opener.open(url + "/api/version", timeout=10) as response:
            if response.status != 200:
                raise Fail(7, f"Версия не подтверждена: ответ {response.status} вместо 200.")
            body = response.read(64 * 1024 + 1)
            if len(body) > 64 * 1024:
                raise Fail(7, "Версия не подтверждена: ответ длиннее 64 КиБ.")
            data = json.loads(body)
        return data["commit"]
    except urllib.error.HTTPError as error:
        raise Fail(7, f"Версия не подтверждена: ответ {error.code} вместо 200.") from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, ssl.SSLError):
            raise Fail(
                7, "Версия не подтверждена: ошибка TLS. Для стенда укажите --ca-file infra/local/certs/rootCA.pem."
            ) from None
        raise Fail(7, f"Версия не подтверждена: адрес {url} недоступен.") from None
    except ssl.SSLError:
        raise Fail(7, "Версия не подтверждена: ошибка TLS.") from None
    except (OSError, http.client.HTTPException):
        raise Fail(7, f"Версия не подтверждена: адрес {url} недоступен.") from None
    except (ValueError, KeyError, TypeError):
        raise Fail(7, "Версия не подтверждена: ответ не JSON с полем commit.") from None


def command_env(args):
    given = [args.environment, args.url, args.sha]
    if not any(given) and args.base is None and args.ca_file is None:
        with connect() as conn:
            rows = call(conn, "current")
        table(["среда", "версия", "адрес", "commit", "база", "изменение", "выпуск", "источник", "время UTC"], rows)
        return
    if not all(given):
        raise Fail(2, "Нужны среда, адрес и SHA: env СРЕДА URL SHA.")
    if not re.fullmatch(URL_PATTERN, args.url):
        raise Fail(2, "Адрес должен иметь вид https://имя или https://имя:порт без пути.")
    if args.base == args.sha:
        raise Fail(2, "--base не может совпадать с SHA.")
    if args.environment == "demo-a" and args.base is None:
        raise Fail(2, "Для demo-a нужен --base: SHA сборки B.")
    commit = fetch_commit(args.url, args.ca_file)
    if commit is None:
        raise Fail(7, "Версия не подтверждена: среда сообщает commit: null, сборка не подтверждена.")
    if commit != args.sha:
        shown = commit if isinstance(commit, str) and re.fullmatch(SHA_PATTERN, commit) else "неверное значение"
        raise Fail(7, f"Версия не подтверждена: среда сообщает commit {shown}, ожидался {args.sha}.")
    say("Версия подтверждена: commit совпадает.")
    with connect() as conn:
        [(version,)] = call(conn, "register", args.environment, args.url, args.sha, args.base, check="env")
    print(f"{args.environment}: версия {version}")


def full_sha(value):
    if not re.fullmatch(SHA_PATTERN, value):
        raise argparse.ArgumentTypeError("нужен полный SHA: 40 символов 0-9 и a-f")
    return value


def log_limit(value):
    if not re.fullmatch(r"[0-9]{1,4}", value) or not 1 <= int(value) <= 1000:
        raise argparse.ArgumentTypeError("нужно число от 1 до 1000")
    return int(value)


def parser():
    root = argparse.ArgumentParser(prog="admin.py", description="Админка реестра доступа QA Studio")
    commands = root.add_subparsers(dest="command", required=True, metavar="команда")
    item = commands.add_parser("list", help="участники и последний вход")
    item.set_defaults(run=command_list)
    item = commands.add_parser("create", help="создать участника и показать пароль")
    item.add_argument("login", help="логин участника")
    item.add_argument("--name", help="имя, по умолчанию равно логину")
    item.add_argument("--allow-redirect", action="store_true", help="разрешить вывод пароля не в терминал")
    item.set_defaults(run=command_create)
    item = commands.add_parser("reset", help="заменить пароль и показать новый")
    item.add_argument("login", help="логин участника")
    item.add_argument("--allow-redirect", action="store_true", help="разрешить вывод пароля не в терминал")
    item.set_defaults(run=command_reset)
    for name, text in (
        ("suspend", "приостановить доступ"),
        ("resume", "возобновить доступ"),
        ("revoke", "отозвать доступ навсегда"),
    ):
        item = commands.add_parser(name, help=text)
        item.add_argument("login", help="логин участника")
        item.set_defaults(run=command_state)
    item = commands.add_parser("log", help="журнал реестра")
    item.add_argument("login", nargs="?", help="только события этого участника")
    item.add_argument("--tests", action="store_true", help="включить события тестовых записей")
    item.add_argument("--limit", type=log_limit, default=100, help="число строк от 1 до 1000, по умолчанию 100")
    item.set_defaults(run=command_log)
    item = commands.add_parser("paid", help="показать, остановить или разрешить платные операции")
    item.add_argument("action", nargs="?", choices=["stop", "allow"], help="stop или allow")
    item.set_defaults(run=command_paid)
    item = commands.add_parser("env", help="показать текущие версии сред или зарегистрировать версию")
    item.add_argument("environment", nargs="?", choices=["stage", "demo-a"], help="среда")
    item.add_argument("url", nargs="?", help="адрес среды, например https://stage.test")
    item.add_argument("sha", nargs="?", type=full_sha, help="полный SHA сборки чата")
    item.add_argument("--base", type=full_sha, help="SHA базы, для demo-a обязателен")
    item.add_argument("--ca-file", help="дополнительный корневой сертификат, для стенда infra/local/certs/rootCA.pem")
    item.set_defaults(run=command_env)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        args.run(args)
    except Fail as error:
        say(error.message)
        return error.code
    except KeyboardInterrupt:
        say("Прервано. Если команда меняла данные, проверьте результат командами list, log, paid или env.")
        return 130
    except Exception as error:
        say(f"Непредвиденная ошибка: {type(error).__name__}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
