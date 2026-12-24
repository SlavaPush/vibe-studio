# vibe-studio

Репозиторий фабрики агентов Vibe Factory, которая разрабатывает и выпускает чат. Здесь же лежат реестр учётных записей и сред с админкой, локальный стенд и файлы сервера.

Чат находится в репозитории [`vibe-chat-app`](https://github.com/SlavaPush/vibe-chat-app) и работает на Render. Участники ставят задачи и подтверждают выпуски в панели Vibe Factory: [`https://vibe-studio.twc1.net/factory/`](https://vibe-studio.twc1.net/factory/). Локально оба репозитория лежат в соседних каталогах.

Правила работы описаны в [`AGENTS.md`](AGENTS.md).

## Состав

| Путь | Назначение | Документация |
| --- | --- | --- |
| `apps/factory/` | Фабрика агентов: приём задач, роли на LangGraph, проверки и выпуск изменений чата в `vibe-chat-app` | [apps/factory/README.md](apps/factory/README.md) |
| `access/` | Реестр учётных записей и сред: миграции, админка, общие примеры проверки пароля | [Контракт доступа](access/contracts/access.md), [админка](access/admin/README.md) |
| `infra/local/` | Локальный стенд: PostgreSQL, Caddy и два контейнера чата | [infra/local/README.md](infra/local/README.md) |
| `infra/server/` | Сервер Vibe Factory: установка, обновление, возврат, копия данных | [infra/server/README.md](infra/server/README.md) |
| `.github/workflows/ci.yml` | Обязательные проверки PR и `main` | Раздел [«CI»](#ci) |
| `.github/workflows/full.yml` | Docker-тесты фабрики, запуск вручную | Раздел [«CI»](#ci) |
| `.github/rulesets/main.json` | Правила ветки `main` | Раздел [«Правила `main`»](#правила-main) |
| `.github/CODEOWNERS` | Пути, изменения которых одобряет владелец | Раздел [«CODEOWNERS»](#codeowners) |

Каталоги `apps/chat`, `apps/qa` и `docs/qa-studio` удалены из репозитория. Корневой `.gitignore` исключает их целиком: локальные файлы прежних копий не попадут в Git.

## Запуск

Запуск, переменные окружения и деплой описаны в README приложений:

- фабрика: раздел [«Запуск локально»](apps/factory/README.md#запуск-локально);
- локальный стенд: [infra/local/README.md](infra/local/README.md);
- сервер: [infra/server/README.md](infra/server/README.md);
- админка реестра: [access/admin/README.md](access/admin/README.md);
- чат: [README чата](https://github.com/SlavaPush/vibe-chat-app/blob/main/apps/chat/README.md) в `vibe-chat-app`.

Нужны Python 3.12, [uv](https://docs.astral.sh/uv/), Node 24 и Docker.

## Проверки

Команды выполняются из корня `vibe-studio` и повторяют задания `ci.yml`. Проверкам нужна отдельная копия `vibe-chat-app` с локальной веткой `main` и полной историей. По умолчанию тесты ищут соседний каталог `../vibe-chat-app`. Для другого расположения задайте абсолютный путь в `VIBE_CHAT_APP_DIR`.

Тесты реестра запускают собственные контейнеры PostgreSQL на свободных портах `127.0.0.1` и не загружают образы, поэтому заранее нужен `postgres:17-alpine`. PostgreSQL-тесты фабрики выполняются при заданной `FACTORY_TEST_POSTGRES_URL`, отдельная база для них описана в [README фабрики](apps/factory/README.md#запуск-локально).

`factory-api`:

```bash
uv sync --locked --directory apps/factory/api
uv run --directory apps/factory/api pytest
```

`factory-web`:

```bash
npm --prefix apps/factory/web ci
npm --prefix apps/factory/web run lint
npm --prefix apps/factory/web run test
npm --prefix apps/factory/web run build
```

`access`:

```bash
uv run --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' python -B -m unittest discover -s access/tests -v
```

Тест Caddy стенда `infra/local/test_caddy.py` в CI не входит. Caddyfile передаёт запросы `/factory/…` на `host.docker.internal`: это имя задаёт Docker Desktop, а Docker на Linux-раннере GitHub его не знает. Тест запускает собственный контейнер с образом Caddy из `infra/local/compose.yaml` и не загружает образ. Запуск на Mac:

```bash
uv run --directory infra/local --no-project --python 3.12 python -B -m unittest test_caddy
```

Задание `factory-sandbox` из `full.yml` собирает образы песочницы, для сборки нужен доступ к реестрам пакетов. В `VIBE_CHAT_APP_DIR` должен быть абсолютный путь к копии продукта:

```bash
docker build -t vibe-factory-sandbox:p4 apps/factory/docker/sandbox
docker build -t factory-python-sandbox:p5 apps/factory/docker/sandbox-python
docker run --rm --pull never -v "$VIBE_CHAT_APP_DIR/apps/chat/web:/src:ro" -v "$VIBE_CHAT_APP_DIR/apps/chat/contracts:/work/contracts:ro" vibe-factory-sandbox:p4 sandbox-smoke /src
env FACTORY_TEST_DOCKER=1 FACTORY_TEST_PYTHON_SANDBOX=1 uv run --directory apps/factory/api pytest -m docker
```

Разбор workflow:

```bash
uvx --from actionlint-py actionlint .github/workflows/*.yml
```

## CI

### Проверки PR и `main`

Workflow `.github/workflows/ci.yml` запускается при `push` в `main` и для каждого pull request. Фильтров путей и условий `if` у заданий нет: каждое задание сообщает результат в каждом PR.

Задания получают права `contents: read` и не используют секреты. Событие `pull_request_target` не используется: код PR выполняется с токеном только для чтения. У каждого шага `actions/checkout` задано `persist-credentials: false`, поэтому токен не остаётся в конфигурации Git, пока выполняется код PR.

Каждый репозиторий получает отдельный каталог в `$GITHUB_WORKSPACE`:

| Каталог | Репозиторий | Ревизия |
| --- | --- | --- |
| `vibe-studio` | Этот репозиторий | Ревизия события: commit `refs/pull/<номер>/merge` для PR, новый commit `main` для `push` |
| `vibe-chat-app` | Продукт | Ветка `main`. Локальная ветка `main` создаётся от `origin/main` |

| Задание | Что выполняет | Копии |
| --- | --- | --- |
| `factory-api` | `uv sync --locked` и `uv run pytest` фабрики на SQLite и PostgreSQL 17 из сервиса задания. Тесты с меткой `docker` пропускаются, их выполняет `full.yml` | `vibe-chat-app` с полной историей. Отдельный шаг проверяет, что локальная `main` совпадает с `origin/main` |
| `factory-web` | `npm ci`, `npm run lint`, `npm run test`, `npm run build` в `apps/factory/web` | — |
| `access` | Тесты реестра, админки и общих примеров проверки пароля | `vibe-chat-app` |

Тесты `access` запускают собственный контейнер PostgreSQL 17. Перед тестами задание загружает `postgres:17-alpine`.

Сверка копии примеров пароля обязательна. Задание `access` задаёт `VIBE_CHAT_APP_DIR`, и тест `test_chat_copy` побайтно сравнивает `access/contracts/password-examples.json` с `apps/chat/contracts/password-examples.json` в `vibe-chat-app`. Неверный путь, отсутствие копии и расхождение завершают задание ошибкой. При заданной переменной тест не пропускается. Копия в продукте обновляется по [контракту доступа](access/contracts/access.md#общие-примеры-проверки-пароля).

### Ручная проверка

Workflow `.github/workflows/full.yml` («Full CI») запускается вручную кнопкой «Run workflow» в разделе Actions и в обязательные проверки не входит. Задание `factory-sandbox`:

1. Получает копию `vibe-chat-app` с полной историей и проверяет, что локальная `main` совпадает с `origin/main`.
2. Загружает `postgres:17-alpine` и собирает образы `vibe-factory-sandbox:p4` и `factory-python-sandbox:p5`.
3. Выполняет `sandbox-smoke`. В контейнер подключаются только каталоги продукта `apps/chat/web` и `apps/chat/contracts`, оба только для чтения.
4. Запускает `pytest -m docker` с `FACTORY_TEST_DOCKER=1` и `FACTORY_TEST_PYTHON_SANDBOX=1`.

### Проверки продукта

Проверки `chat-api`, `chat-web`, `chat-containers` и `factory-paths` выполняются в `vibe-chat-app`. Проверка `factory-paths` запускает `apps/factory/api/scripts/check_branch.py` и политику `apps/factory/policies/paths.yaml` из `vibe-studio` по полному SHA, закреплённому в workflow продукта. После изменения этих файлов SHA в продукте нужно обновить.

Тест Caddy стенда и реальные интеграции с GitHub, Render и моделями в CI не входят.

## CODEOWNERS

`.github/CODEOWNERS` назначает владельца `@SlavaPush` для `.github`, фабрики, manifest и lock-файлов (`package.json`, `package-lock.json`, `pyproject.toml`, `uv.lock`) и тестов `*.test.*`. Правило действует, когда ruleset `main` требует одобрения владельцев кода. Правила путей чата находятся в `CODEOWNERS` продукта.

## Правила `main`

Файл `.github/rulesets/main.json` описывает ruleset ветки по умолчанию (`~DEFAULT_BRANCH`) в формате импорта GitHub, `enforcement: active`. Ruleset требует:

- запрет удаления ветки (`deletion`) и force push (`non_fast_forward`);
- изменения только через pull request: 0 обязательных одобрений, одобрение владельца кода по `.github/CODEOWNERS`, снятие прежних одобрений после нового push;
- успешные проверки `factory-api`, `factory-web` и `access` от GitHub Actions (`integration_id: 15368`) без требования актуальной базы.

Имя обязательной проверки равно идентификатору задания в `ci.yml`. Задания `full.yml` и проверки продукта в список не входят. Обязательное задание нельзя запускать с фильтром путей или условием `if`. При фильтре путей проверка не сообщается, и PR ждёт её бесконечно. Пропуск по условию GitHub засчитывает как успех.

Обходит ruleset только роль администратора репозитория (`RepositoryRole`, `actor_id: 5`, `bypass_mode: always`).

После изменения заданий сверьте имена. Обе команды должны вывести одинаковые списки:

```bash
jq -r '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context' .github/rulesets/main.json | sort
yq -r '.jobs | keys | .[]' .github/workflows/ci.yml | sort
```

### Обновление ruleset на GitHub

Изменение `main.json` само не меняет настройки GitHub. Если из `ci.yml` удалено обязательное задание, PR ждёт его результата, пока ruleset не обновлён. Обновляйте существующий ruleset `main` с id `25773760`. Второй ruleset не создавайте: GitHub применяет все активные ruleset.

```bash
gh api -X PUT repos/SlavaPush/vibe-studio/rulesets/25773760 --input .github/rulesets/main.json
```

Команда меняет настройки репозитория, её выполняет владелец по отдельному решению.

Сверка действующего ruleset:

1. `GET /repos/SlavaPush/vibe-studio/rulesets` возвращает `id` ruleset `main`.
2. `GET /repos/SlavaPush/vibe-studio/rulesets/{id}` возвращает действующий ruleset.
3. Сравнить с `main.json` поля `name`, `target`, `enforcement`, `conditions`, `bypass_actors` и параметры всех правил. Служебные поля ответа (`id`, `node_id`, `_links`, `source`, `source_type`, `created_at`, `updated_at`, `current_user_can_bypass`) не сравниваются.

## Лицензии

Репозиторий и фабрика распространяются по лицензии MIT: `LICENSE`, `apps/factory/LICENSE`.

UI-библиотеки панели. Версии и лицензии сверены с `package-lock.json` 21 декабря 2026.

| Библиотека | Где используется | Лицензия |
| --- | --- | --- |
| shadcn/ui | панель фабрики: компоненты скопированы в `apps/factory/web/src/components/ui/` | MIT |
| Radix Primitives (`radix-ui` 1.8.1) | панель фабрики: основа компонентов shadcn/ui | MIT |
| Tailwind CSS 4.3.3 | панель фабрики: стили | MIT |
| `class-variance-authority` 0.7.1 | панель фабрики: варианты компонентов | Apache-2.0 |
| `cn` 0.5.0 | панель фабрики: объединение классов | MIT |

Исходники Affect UI Pro в репозиторий не добавляются.

## Проверка отсутствия секретов

Перед каждым commit выполнить из корня репозитория:

1. Префиксы ключей Anthropic, OpenAI и Supabase:

   ```bash
   git grep -nE 'sk-ant-|sk-proj-|sb_secret_'
   ```

   Допустимы только шаблоны без значений: сама команда в этом `README.md`, регулярные выражения в `apps/factory/api/app/rework.py`, `apps/factory/api/app/secret_scan.py` и `apps/factory/api/tests/test_public_texts.py` и описание очистки в `apps/factory/contracts/integrations.md`.

2. Закрытые ключи и файлы окружения. Обе команды должны вернуть пустой результат.

   ```bash
   git grep -nE 'BEGIN (RSA |EC )?PRIVATE KEY'
   git ls-files | grep -E '(^|/)\.env$|\.pem$'
   ```

3. Шаблоны `.env.example`: у ключей, паролей и строк подключения значение пустое. Команда должна вывести `0` для каждого файла.

   ```bash
   grep -cE '^(ANTHROPIC_API_KEY|OPENAI_API_KEY|RENDER_API_KEY|FACTORY_REGISTRY_URL|POSTGRES_PASSWORD|CHAT_STAGE_PASSWORD|CHAT_PROD_PASSWORD|FACTORY_DB_PASSWORD|REGISTRY_ADMIN_PASSWORD|CHAT_ANTHROPIC_API_KEY|CHAT_OPENAI_API_KEY|REGISTRY_ADMIN_URL)=.+' apps/factory/.env.example infra/local/.env.example access/admin/.env.example
   ```

4. Личные данные: адреса почты в отслеживаемых файлах. Допустимы только служебные и тестовые адреса (`git@github.com`, адреса в тестовых данных и строках подключения локальной БД).

   ```bash
   git grep -hoE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' | sort -u
   ```

В репозиторий не входят закрытые материалы курса: доска, транскрипции занятий и планирующие документы проекта. Ключ GitHub App фабрики хранится вне репозитория (`GITHUB_APP_PRIVATE_KEY_PATH`).
