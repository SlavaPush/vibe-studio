import hashlib
import io
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from app.sandbox import (
    API_COMPAT,
    API_TEST,
    API_TEST_COMMAND,
    COMPAT_COMMANDS,
    JUNIT_SUFFIX,
    MARKER,
    CappedLog,
    Sandbox,
    SandboxError,
    mount,
)
from app.schemas import CheckResult, TaskEventType

logger = logging.getLogger("factory.python_sandbox")

PYTHON_SANDBOX_IMAGE = "factory-python-sandbox:p5"
POSTGRES_IMAGE = "postgres:17-alpine"
INSTALL_STEP = "api-install"
TEST_STEP = API_TEST
INSTALL_COMMAND = "uv sync --locked --no-install-project"
TEST_COMMAND = API_TEST_COMMAND
TEST_ARGS = ("sandbox-python-step", "test")
INSTALL_TIMEOUT = 600
TEST_TIMEOUT = 900
PG_WAIT_SECONDS = 60.0
PG_POLL_SECONDS = 1.0
PG_USER = "70:70"
PG_MEMORY = "512m"
PG_CPUS = "1"
PG_PIDS = 256
TEST_DATABASE_URL = "postgresql://vibe:vibe@postgres:5432/vibe_test"
LOCK_FILES = ("pyproject.toml", "uv.lock")
JUNIT_NAME = JUNIT_SUFFIX
COMPAT_STEP = API_COMPAT
COMPAT_BASE, COMPAT_SCHEMA, COMPAT_RETEST = COMPAT_COMMANDS
APPLY_SCHEMA = (
    "import os, sys, psycopg\n"
    "with psycopg.connect(os.environ['TEST_DATABASE_URL'], user='chat_stage', "
    "options='-c search_path=chat_stage', autocommit=True) as conn:\n"
    "    conn.execute(open(sys.argv[1], encoding='utf-8').read())\n"
)
RESTORE_PATH = "/restore/base.sql"
RESTORE_ROLES = (
    "CREATE ROLE registry_owner; CREATE ROLE registry_admin; CREATE ROLE factory; CREATE ROLE qa_api; "
    "CREATE ROLE chat_stage LOGIN PASSWORD 'vibe'; CREATE ROLE chat_demo_a; CREATE ROLE qa_runner;"
)
LOCK_STEP = "lock-python"
LOCK_COMMAND = "uv lock"
LOCK_TIMEOUT = 600


def env_files(root: Path) -> list[str]:
    found = []
    for directory, dirs, names in os.walk(root):
        for name in [*dirs, *names]:
            if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
                found.append((Path(directory) / name).relative_to(root).as_posix())
    return sorted(found)


class PythonSandbox:
    def __init__(
        self,
        sandbox: Sandbox,
        *,
        image: str = PYTHON_SANDBOX_IMAGE,
        postgres_image: str = POSTGRES_IMAGE,
        volume_prefix: str = "factory-py-",
    ) -> None:
        self.sandbox = sandbox
        self.image = image
        self.postgres_image = postgres_image
        self.volume_prefix = volume_prefix

    def require_images(self) -> None:
        for image in (self.image, self.postgres_image):
            if self.sandbox._docker("image", "inspect", image) != 0:
                raise SandboxError(
                    f"Образ {image} не найден или Docker не запущен. Соберите образ песочницы Python командой "
                    f"docker build -t {self.image} apps/factory/docker/sandbox-python и загрузите PostgreSQL "
                    f"командой docker pull {self.postgres_image}."
                )

    def check_source(self, src: Path) -> None:
        for name in LOCK_FILES:
            path = src / "api" / name
            if path.is_symlink() or not path.is_file():
                raise SandboxError(f"В рабочей копии нет обычного файла api/{name}.")
        found = env_files(src)
        if found:
            raise SandboxError(f"Рабочая копия содержит файлы окружения: {', '.join(found[:5])}.")

    def remove_stale(self) -> None:
        for listing, removal in ((["ps", "-aq"], ["rm", "-f"]), (["network", "ls", "-q"], ["network", "rm"])):
            output = io.BytesIO()
            try:
                code = self.sandbox.runner(
                    ["docker", *listing, "--filter", f"label={self.sandbox.label}"], 60, CappedLog(output, 1024 * 1024)
                )
            except (OSError, subprocess.TimeoutExpired):
                logger.exception("docker %s failed", listing[0])
                continue
            if code != 0:
                continue
            for item in output.getvalue().decode("utf-8", "replace").split():
                self.sandbox._docker(*removal, item, timeout=30)

    def run_api_tests(
        self, task_id: str, src: Path, context: dict[str, str] | None = None, *, junit: bool = False,
        reuse: bool = True,
    ) -> list[CheckResult]:
        return self._run_api_tests(task_id, src, context, junit=junit, reuse=reuse)

    def tree_key(self, *trees: tuple[str, Path]) -> str | None:
        return self.sandbox.tree_hash([self.image, self.postgres_image], list(trees))

    def _run_api_tests(
        self,
        task_id: str,
        src: Path,
        context: dict[str, str] | None = None,
        command: list[str] | None = None,
        *,
        junit: bool = False,
        reuse: bool = True,
    ) -> list[CheckResult]:
        self.sandbox.check_cancelled(task_id)
        self.require_images()
        self.check_source(src)
        shown = TEST_COMMAND if command is None else shlex.join(command)
        argv = [*(command or TEST_ARGS), *([f"--junitxml=/out/{JUNIT_NAME}"] if junit else [])]
        key = self.tree_key(("src", src))
        found = self.sandbox.cached(task_id, key, shlex.join(argv)) if reuse else None
        if found is not None:
            return [self.sandbox.replay(task_id, found, TEST_STEP, None, context)]
        volume, install = self.ensure_deps(task_id, src, context)
        checks = [] if install is None else [install]
        if install is not None and install.exit_code != 0:
            return checks
        self.sandbox.check_cancelled(task_id)
        checks.append(self._tests(task_id, src, volume, context, shown, argv, key, junit))
        return checks

    def volume_ready(self, task_id: str, volume: str) -> bool:
        if self.sandbox._docker("volume", "inspect", volume) != 0:
            return False
        name = f"factory-probe-{os.urandom(4).hex()}"
        args = self.sandbox.base_args(name, network=False)
        args += mount("volume", volume, "/deps", readonly=True)
        args += [self.image, "test", "-f", MARKER]
        try:
            return self.sandbox._container(task_id, name, args, 60, None) == 0
        finally:
            self.sandbox._docker("rm", "-f", name, timeout=30)

    def ensure_deps(
        self, task_id: str, src: Path, context: dict[str, str] | None
    ) -> tuple[str, CheckResult | None]:
        digest = hashlib.sha256()
        for name in LOCK_FILES:
            data = (src / "api" / name).read_bytes()
            digest.update(f"{name}\0{len(data)}\0".encode())
            digest.update(data)
        volume = self.volume_prefix + digest.hexdigest()[:16]
        with self.sandbox._install_lock(volume):
            if self.volume_ready(task_id, volume):
                return volume, None
            self.sandbox._docker("volume", "rm", "-f", volume)
            complete = False
            files = Path(tempfile.mkdtemp(dir=self.sandbox.workspace.root, prefix=".pydeps-"))
            try:
                files.chmod(0o755)
                for name in LOCK_FILES:
                    shutil.copyfile(src / "api" / name, files / name)
                    (files / name).chmod(0o644)

                def install_args(name: str, out: Path) -> list[str]:
                    args = self.sandbox.base_args(name, network=True)
                    args += mount("bind", files, "/src", readonly=True)
                    args += mount("volume", volume, "/deps", readonly=False)
                    return args + [self.image, "sandbox-python-step", "install"]

                result = self._run(task_id, INSTALL_STEP, INSTALL_COMMAND, install_args, INSTALL_TIMEOUT, context)
                if result.exit_code == 0:
                    if not self.volume_ready(task_id, volume):
                        raise SandboxError("Установка зависимостей API не подтвердила готовность тома.")
                    complete = True
            finally:
                shutil.rmtree(files, ignore_errors=True)
                if not complete:
                    self.sandbox._docker("volume", "rm", "-f", volume)
            return volume, result

    def postgres_args(self, name: str, network: str, restore: Path | None = None) -> list[str]:
        size = self.sandbox.policy.tmpfs_size
        return [
            "create", "--pull", "never", "--name", name,
            "--label", self.sandbox.label,
            "--network", network,
            "--network-alias", "postgres",
            "--log-driver", "none",
            "--user", PG_USER,
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only",
            "--tmpfs", f"/var/lib/postgresql/data:rw,uid=70,gid=70,mode=0700,size={size}",
            "--tmpfs", "/var/run/postgresql:rw,uid=70,gid=70,mode=0755,size=16m",
            "--tmpfs", f"/tmp:rw,size={size}",
            "--memory", PG_MEMORY,
            "--cpus", PG_CPUS,
            "--pids-limit", str(PG_PIDS),
            "--env", "POSTGRES_USER=vibe",
            "--env", "POSTGRES_PASSWORD=vibe",
            "--env", "POSTGRES_DB=vibe",
            *(mount("bind", restore, RESTORE_PATH, readonly=True) if restore is not None else []),
            self.postgres_image,
        ]

    def wait_postgres(self, task_id: str, name: str) -> None:
        deadline = time.monotonic() + PG_WAIT_SECONDS
        while True:
            self.sandbox.check_cancelled(task_id)
            if self.sandbox._docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "vibe", "-d", "vibe") == 0:
                return
            if time.monotonic() >= deadline:
                raise SandboxError(f"PostgreSQL для тестов API не запустился за {int(PG_WAIT_SECONDS)} с.")
            time.sleep(PG_POLL_SECONDS)

    def _psql(self, postgres: str, database: str, *args: str) -> int:
        return self.sandbox._docker(
            "exec", postgres, "psql", "-U", "vibe", "-d", database, "-v", "ON_ERROR_STOP=1", "-q", *args,
            timeout=TEST_TIMEOUT,
        )

    def _restore(self, postgres: str) -> bool:
        if self._psql(postgres, "vibe", "-c", "CREATE DATABASE vibe_test") != 0:
            return False
        if self._psql(postgres, "vibe_test", "-c", RESTORE_ROLES, "-f", RESTORE_PATH) == 0:
            return True
        if self._psql(postgres, "vibe", "-c", "DROP DATABASE IF EXISTS vibe_test") != 0:
            raise SandboxError("Не удалось очистить временную PostgreSQL после неудачного восстановления данных.")
        return False

    def _dump(self, postgres: str, path: Path) -> None:
        temp = path.with_name(f".{path.name}.tmp")
        try:
            with open(temp, "wb") as file:
                log = CappedLog(file, self.sandbox.policy.artifact_bytes)
                code = self.sandbox.runner(
                    ["docker", "exec", postgres, "pg_dump", "-U", "vibe", "-d", "vibe_test"],
                    TEST_TIMEOUT, log,
                )
            if code == 0 and not log.truncated:
                os.replace(temp, path)
        except (OSError, subprocess.TimeoutExpired):
            logger.exception("pg_dump failed")
        finally:
            temp.unlink(missing_ok=True)

    @contextmanager
    def _database(self, task_id: str, restore: Path | None = None) -> Iterator[tuple[str, str]]:
        suffix = os.urandom(4).hex()
        network = f"factory-pynet-{task_id}-{suffix}"
        postgres = f"factory-{task_id}-pg-{suffix}"
        try:
            if self.sandbox._docker("network", "create", "--internal", "--label", self.sandbox.label, network) != 0:
                raise SandboxError("Не удалось создать внутреннюю сеть Docker для тестов API.")
            if self.sandbox._docker(*self.postgres_args(postgres, network, restore)) != 0:
                raise SandboxError("Не удалось создать контейнер PostgreSQL для тестов API.")
            if self.sandbox._docker("start", postgres) != 0:
                raise SandboxError("Не удалось запустить контейнер PostgreSQL для тестов API.")
            self.wait_postgres(task_id, postgres)
            yield network, postgres
        finally:
            if self.sandbox._docker("rm", "-f", postgres, timeout=30) != 0:
                logger.warning("docker rm %s failed", postgres)
            if self.sandbox._docker("network", "rm", network, timeout=30) != 0:
                logger.warning("docker network rm %s failed", network)

    def _client_args(
        self, name: str, network: str, src: Path, volume: str, command: list[str], out: Path | None = None
    ) -> list[str]:
        args = self.sandbox.base_args(name, network=True)
        args += ["--network", network]
        args += ["--env", f"TEST_DATABASE_URL={TEST_DATABASE_URL}", "--env", "PYTHONDONTWRITEBYTECODE=1"]
        args += mount("bind", src, "/src", readonly=True)
        args += mount("volume", volume, "/deps", readonly=True)
        if out is not None:
            args += mount("bind", out, "/out", readonly=False)
        return args + [self.image, *command]

    def _tests(
        self,
        task_id: str,
        src: Path,
        volume: str,
        context: dict[str, str] | None,
        shown: str,
        argv: list[str],
        key: str | None,
        junit: bool,
    ) -> CheckResult:
        with self._database(task_id) as (network, _):
            return self._run(
                task_id, TEST_STEP, shown,
                lambda name, out: self._client_args(name, network, src, volume, argv, out if junit else None),
                TEST_TIMEOUT, context, key=key, cache_name=shlex.join(argv),
            )

    def base_dump(self, task_id: str, key: str | None) -> Path | None:
        if key is None:
            return None
        return self.sandbox.artifacts_dir / task_id / f"{COMPAT_STEP}-base-{key.rsplit(':', 1)[-1][:32]}.sql"

    def api_compat(
        self, task_id: str, base_src: Path, task_src: Path, context: dict[str, str] | None = None,
        *, reuse: bool = True,
    ) -> list[CheckResult]:
        self.sandbox.check_cancelled(task_id)
        self.require_images()
        self.check_source(base_src)
        self.check_source(task_src)
        base_key = self.tree_key(("base", base_src))
        both_key = self.tree_key(("base", base_src), ("task", task_src))
        steps = (
            (COMPAT_BASE, base_src, list(TEST_ARGS), base_key),
            (COMPAT_SCHEMA, task_src, ["/deps/venv/bin/python", "-c", APPLY_SCHEMA, "/src/api/app/schema.sql"], both_key),
            (COMPAT_RETEST, base_src, list(TEST_ARGS), both_key),
        )
        found: list[CheckResult] = []
        for shown, _, _, key in (steps if reuse else ()):
            hit = self.sandbox.cached(task_id, key, shown)
            if hit is None:
                break
            found.append(hit)
            if hit.exit_code != 0:
                break
        if len(found) == 2 and found[-1].exit_code == 0:
            found.pop()
        if found and (len(found) == len(steps) or found[-1].exit_code != 0):
            return [self.sandbox.replay(task_id, hit, COMPAT_STEP, None, context) for hit in found]
        dump = self.base_dump(task_id, base_key)
        if found and (dump is None or not dump.is_file()):
            found = []
        volume, install = self.ensure_deps(task_id, base_src, context)
        checks = [] if install is None else [install]
        if install is not None and install.exit_code != 0:
            return checks
        with self._database(task_id, dump if found else None) as (network, postgres):
            if found and not self._restore(postgres):
                found = []
            checks += [self.sandbox.replay(task_id, hit, COMPAT_STEP, None, context) for hit in found]
            for shown, src, argv, key in steps[len(found):]:
                self.sandbox.check_cancelled(task_id)
                result = self._run(
                    task_id, COMPAT_STEP, shown,
                    lambda name, out, src=src, argv=argv: self._client_args(name, network, src, volume, argv),
                    TEST_TIMEOUT, context, key=key,
                )
                checks.append(result)
                if result.exit_code != 0:
                    break
                if shown == COMPAT_BASE and dump is not None:
                    self._dump(postgres, dump)
        return checks

    def lock(self, task_id: str, root: Path) -> CheckResult:
        self.sandbox.check_cancelled(task_id)
        self.require_images()
        api = root / "api"
        files = Path(tempfile.mkdtemp(dir=self.sandbox.workspace.root, prefix=".pylock-"))
        try:
            files.chmod(0o755)
            for name in LOCK_FILES:
                shutil.copyfile(api / name, files / name)
                (files / name).chmod(0o644)

            def lock_args(name: str, out: Path) -> list[str]:
                args = self.sandbox.base_args(name, network=True)
                args += mount("bind", files, "/src", readonly=True)
                args += mount("bind", out, "/out", readonly=False)
                return args + [self.image, "sandbox-python-step", "lock"]

            def keep(out: Path) -> None:
                result = out / "uv.lock"
                if result.is_symlink() or not result.is_file():
                    raise SandboxError("Шаг lock не вернул uv.lock.")
                if result.stat().st_size > self.sandbox.workspace.paths.max_lock_bytes:
                    raise SandboxError("uv.lock больше допустимого размера lock-файла.")
                shutil.copyfile(result, api / "uv.lock")

            return self._run(task_id, LOCK_STEP, LOCK_COMMAND, lock_args, LOCK_TIMEOUT, None, keep)
        finally:
            shutil.rmtree(files, ignore_errors=True)

    def _run(
        self,
        task_id: str,
        step: str,
        command: str,
        build_args: Callable[[str, Path], list[str]],
        timeout: float,
        context: dict[str, str] | None,
        keep: Callable[[Path], None] | None = None,
        key: str | None = None,
        cache_name: str | None = None,
    ) -> CheckResult:
        task_dir = self.sandbox.artifacts_dir / task_id
        number = self.sandbox._next_number(task_dir, step)
        name = f"factory-{task_id}-{step}-{number}"
        log_name = f"{step}-{number}.log"
        names = [log_name]
        out = Path(tempfile.mkdtemp(dir=self.sandbox.workspace.root, prefix=".pyout-"))
        try:
            out.chmod(0o777)
            args = build_args(name, out)
            started = time.monotonic()
            try:
                with open(task_dir / log_name, "wb") as file:
                    log = CappedLog(file, self.sandbox.policy.log_bytes)
                    exit_code = self.sandbox._container(task_id, name, args, timeout, log)
                    if log.truncated:
                        file.write("\n[журнал обрезан]\n".encode())
            finally:
                self.sandbox._docker("rm", "-f", name, timeout=30)
            duration_ms = int((time.monotonic() - started) * 1000)
            junit = out / JUNIT_NAME
            if junit.is_file() and not junit.is_symlink() and junit.stat().st_size <= self.sandbox.policy.artifact_bytes:
                names.append(f"{step}-{number}-{JUNIT_NAME}")
                shutil.copyfile(junit, task_dir / names[-1])
            if exit_code == 0 and keep is not None:
                keep(out)
        finally:
            shutil.rmtree(out, ignore_errors=True)
        result = CheckResult(
            command=command,
            exit_code=exit_code,
            duration_ms=duration_ms,
            artifact_urls=[f"/api/tasks/{task_id}/artifacts/{item}" for item in names],
        )
        payload = {"command": command, "exit_code": exit_code, "duration_ms": duration_ms, "step": step}
        self.sandbox.store.add_event(
            task_id,
            TaskEventType.check_result,
            payload | (context or {}),
            tool="sandbox",
            artifact=log_name,
        )
        self.sandbox.remember(task_id, key, cache_name or command, result)
        return result
