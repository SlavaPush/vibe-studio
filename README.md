# vibe-studio

Репозиторий инструментов Vibe Studio: фабрика агентов Vibe Factory, QA Studio, реестр учётных записей и сред с админкой, локальный стенд и документация.

Чат, который меняет фабрика и проверяет QA Studio, находится в репозитории [`vibe-chat-app`](https://github.com/SlavaPush/vibe-chat-app). Постоянные тесты Playwright находятся в [`vibe-chat-e2e`](https://github.com/SlavaPush/vibe-chat-e2e). Локально три репозитория лежат в соседних каталогах.

Правила работы описаны в [`AGENTS.md`](AGENTS.md). Обзор QA Studio находится в [`docs/qa-studio/README.md`](docs/qa-studio/README.md).

## Состав

| Путь | Назначение | Документация |
| --- | --- | --- |
| `apps/factory/` | Фабрика агентов: приём задач, роли на LangGraph, проверки и выпуск изменений чата в `vibe-chat-app` | [apps/factory/README.md](apps/factory/README.md) |
| `apps/qa/` | QA Studio: API, исполнитель, панель, чтение изменений и правила выбора проверок | [Контракт](apps/qa/contracts/api.md), [панель](apps/qa/web/README.md) |
| `access/` | Реестр учётных записей и сред: миграции, админка, общие примеры проверки пароля | [Контракт доступа](access/contracts/access.md), [админка](access/admin/README.md) |
| `infra/local/` | Локальный стенд: PostgreSQL, Caddy и два контейнера чата | [infra/local/README.md](infra/local/README.md) |
| `docs/qa-studio/` | План, журнал, архитектура и критерии MVP QA Studio | [docs/qa-studio/README.md](docs/qa-studio/README.md) |
| `docs/demo.md` | Демонстрационные запросы учебной версии чата | [docs/demo.md](docs/demo.md) |
| `.github/workflows/ci.yml` | Обязательные проверки PR и `main` | Раздел [«CI»](#ci) |
| `.github/workflows/full.yml` | Docker-тесты фабрики, запуск вручную | Раздел [«CI»](#ci) |
| `.github/rulesets/main.json` | Правила ветки `main` | Раздел [«Правила `main`»](#правила-main) |
| `.github/CODEOWNERS` | Пути, изменения которых одобряет владелец | Раздел [«CODEOWNERS»](#codeowners) |

Каталог `apps/chat` удалён из репозитория в `QA-5.2`. Корневой `.gitignore` исключает его целиком: локальные файлы окружения и сборки прежней копии чата не попадут в Git.

## Запуск

Запуск, переменные окружения и деплой описаны в README приложений:

- фабрика: раздел [«Запуск локально»](apps/factory/README.md#запуск-локально);
- локальный стенд и QA Studio: [infra/local/README.md](infra/local/README.md), панель QA Studio: [apps/qa/web/README.md](apps/qa/web/README.md);
- админка реестра: [access/admin/README.md](access/admin/README.md);
- чат: [README чата](https://github.com/SlavaPush/vibe-chat-app/blob/main/apps/chat/README.md) в `vibe-chat-app`.

Нужны Python 3.12, [uv](https://docs.astral.sh/uv/), Node 24 и Docker.

## Проверки

Команды выполняются из корня `vibe-studio` и повторяют задания `ci.yml`. Проверкам нужны отдельные копии `vibe-chat-app` и `vibe-chat-e2e` с локальной веткой `main` и полной историей. По умолчанию тесты ищут соседние каталоги `../vibe-chat-app` и `../vibe-chat-e2e`. Для другого расположения задайте абсолютные пути в `VIBE_CHAT_APP_DIR` и `VIBE_CHAT_E2E_DIR`.

Тесты API QA Studio и реестра запускают собственные контейнеры PostgreSQL на свободных портах `127.0.0.1` и не загружают образы, поэтому заранее нужен `postgres:17-alpine`. PostgreSQL-тесты фабрики выполняются при заданной `FACTORY_TEST_POSTGRES_URL`, отдельная база для них описана в [README фабрики](apps/factory/README.md#запуск-локально).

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

`qa-api`:

```bash
uv sync --locked --directory apps/qa/api
uv run --directory apps/qa/api pytest
uv run --no-project --python 3.12 python -B -m unittest discover -s apps/qa/tests
uv run --no-project --python 3.12 python -B -m unittest apps.qa.changes.tests.test_reader apps.qa.changes.tests.test_rules
uv run --directory infra/local --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' python -B -m unittest test_build_tests test_run_attempt
```

Тест Caddy стенда `infra/local/test_caddy.py` в CI не входит. Caddyfile передаёт запросы `/qa/api/…` и `/factory/…` на `host.docker.internal`: это имя задаёт Docker Desktop, а Docker на Linux-раннере GitHub его не знает. Тест запускает собственный контейнер с образом Caddy из `infra/local/compose.yaml` и не загружает образ. Все тесты стенда на Mac:

```bash
uv run --directory infra/local --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' python -B -m unittest
```

`qa-web`:

```bash
npm --prefix apps/qa/web ci
npm --prefix apps/qa/web run lint
npm --prefix apps/qa/web test
npm --prefix apps/qa/web run build
```

`access`:

```bash
uv run --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' python -B -m unittest discover -s access/tests -v
```

Задание `factory-sandbox` из `full.yml` собирает образы песочницы, для сборки нужен доступ к реестрам пакетов. В `VIBE_CHAT_APP_DIR` должен быть абсолютный путь к копии продукта:

```bash
docker build -t vibe-factory-sandbox:p4 apps/factory/docker/sandbox
docker build -t factory-python-sandbox:p5 apps/factory/docker/sandbox-python
docker run --rm --pull never -v "$VIBE_CHAT_APP_DIR/apps/chat/web:/src:ro" -v "$VIBE_CHAT_APP_DIR/apps/chat/contracts:/work/contracts:ro" vibe-factory-sandbox:p4 sandbox-smoke /src
env FACTORY_TEST_DOCKER=1 FACTORY_TEST_PYTHON_SANDBOX=1 uv run --directory apps/factory/api pytest -m docker
```

Тесты исполнителя QA Studio в CI не входят. Им нужен образ `vibe-chat-e2e:b51462dc932afd69cdea45f36126672e963abea4`, который собирает `infra/local/build-tests.sh` на стенде. Одна из проверок исполнителя зависит от времени и под нагрузкой может не пройти. Запуск на машине со стендом:

```bash
uv run --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' python -B -m unittest discover -s apps/qa/runner/tests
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
| `vibe-chat-e2e` | Тесты Playwright | Ветка `main` |

| Задание | Что выполняет | Копии |
| --- | --- | --- |
| `factory-api` | `uv sync --locked` и `uv run pytest` фабрики на SQLite и PostgreSQL 17 из сервиса задания. Тесты с меткой `docker` пропускаются, их выполняет `full.yml` | `vibe-chat-app` с полной историей. Отдельный шаг проверяет, что локальная `main` совпадает с `origin/main` |
| `factory-web` | `npm ci`, `npm run lint`, `npm run test`, `npm run build` в `apps/factory/web` | — |
| `qa-api` | Тесты API QA Studio, примеры контракта `apps/qa/tests`, чтение изменений и правила выбора проверок `apps/qa/changes`, тесты стенда `test_build_tests` и `test_run_attempt` в `infra/local` | `vibe-chat-app` и `vibe-chat-e2e` с полной историей |
| `qa-web` | `npm ci`, `npm run lint`, `npm test`, `npm run build` в `apps/qa/web` | — |
| `access` | Тесты реестра, админки и общих примеров проверки пароля | `vibe-chat-app` |

Тесты `qa-api` и `access` запускают собственные контейнеры PostgreSQL 17. Перед тестами задания загружают `postgres:17-alpine`.

Сверка копии примеров пароля обязательна. Задание `access` задаёт `VIBE_CHAT_APP_DIR`, и тест `test_chat_copy` побайтно сравнивает `access/contracts/password-examples.json` с `apps/chat/contracts/password-examples.json` в `vibe-chat-app`. Неверный путь, отсутствие копии и расхождение завершают задание ошибкой. При заданной переменной тест не пропускается. Копия в продукте обновляется по [контракту доступа](access/contracts/access.md#общие-примеры-проверки-пароля).

### Ручная проверка

Workflow `.github/workflows/full.yml` («Full CI») запускается вручную кнопкой «Run workflow» в разделе Actions и в обязательные проверки не входит. Задание `factory-sandbox`:

1. Получает копию `vibe-chat-app` с полной историей и проверяет, что локальная `main` совпадает с `origin/main`.
2. Загружает `postgres:17-alpine` и собирает образы `vibe-factory-sandbox:p4` и `factory-python-sandbox:p5`.
3. Выполняет `sandbox-smoke`. В контейнер подключаются только каталоги продукта `apps/chat/web` и `apps/chat/contracts`, оба только для чтения.
4. Запускает `pytest -m docker` с `FACTORY_TEST_DOCKER=1` и `FACTORY_TEST_PYTHON_SANDBOX=1`.

### Проверки продукта

Проверки `chat-api`, `chat-web`, `chat-containers` и `factory-paths` выполняются в `vibe-chat-app`. Проверка `factory-paths` запускает `apps/factory/api/scripts/check_branch.py` и политику `apps/factory/policies/paths.yaml` из `vibe-studio` по полному SHA, закреплённому в workflow продукта. После изменения этих файлов SHA в продукте нужно обновить.

Тесты исполнителя QA Studio, тест Caddy стенда и реальные интеграции с GitHub, Render и моделями в CI не входят.

## CODEOWNERS

`.github/CODEOWNERS` назначает владельца `@SlavaPush` для `.github`, фабрики, manifest и lock-файлов (`package.json`, `package-lock.json`, `pyproject.toml`, `uv.lock`) и тестов `*.test.*`. Правило действует, когда ruleset `main` требует одобрения владельцев кода. Правила путей чата находятся в `CODEOWNERS` продукта.

## Правила `main`

Файл `.github/rulesets/main.json` описывает ruleset ветки по умолчанию (`~DEFAULT_BRANCH`) в формате импорта GitHub, `enforcement: active`. Ruleset требует:

- запрет удаления ветки (`deletion`) и force push (`non_fast_forward`);
- изменения только через pull request: 0 обязательных одобрений, одобрение владельца кода по `.github/CODEOWNERS`, снятие прежних одобрений после нового push;
- успешные проверки `factory-api`, `factory-web`, `qa-api`, `qa-web` и `access` от GitHub Actions (`integration_id: 15368`) без требования актуальной базы.

Имя обязательной проверки равно идентификатору задания в `ci.yml`. Задания `full.yml` и проверки продукта в список не входят. Обязательное задание нельзя запускать с фильтром путей или условием `if`. При фильтре путей проверка не сообщается, и PR ждёт её бесконечно. Пропуск по условию GitHub засчитывает как успех.

Обходит ruleset только роль администратора репозитория (`RepositoryRole`, `actor_id: 5`, `bypass_mode: always`).

После изменения заданий сверьте имена. Обе команды должны вывести одинаковые списки:

```bash
jq -r '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context' .github/rulesets/main.json | sort
yq -r '.jobs | keys | .[]' .github/workflows/ci.yml | sort
```

### Переход от прежних требований

На GitHub действует ruleset `main` с id `25773760`. Он требует проверки `chat-api`, `chat-web`, `chat-containers` и `office-paths` из ветки `main` на commit `b23d73f`. В новом `ci.yml` этих заданий нет. Порядок перехода:

1. Слить `QA-5.2` в `docs/qa-studio`. Ruleset на GitHub не менять.
2. Открыть PR из `docs/qa-studio` в `main`. В PR запускается новый `ci.yml`. Прежние `chat-api`, `chat-web` и `chat-containers` в PR не сообщаются, поэтому слияние заблокировано. Проверка `office-paths` пропускается: ветка PR не `office/*`.
3. Дождаться успешного результата `factory-api`, `factory-web`, `qa-api`, `qa-web` и `access` на последнем commit PR.
4. Обновить существующий ruleset `25773760` из рабочей копии с новой версией `main.json`. Второй ruleset не создавать: GitHub применяет все активные ruleset, и прежние требования сохранились бы.

   ```bash
   gh api -X PUT repos/SlavaPush/vibe-studio/rulesets/25773760 --input .github/rulesets/main.json
   ```

5. Сверить действующий ruleset с файлом и слить PR без обхода правил.
6. Проверить запуск `ci.yml` на `push` в `main`. Открыть проверочный PR: пять проверок сообщаются и проходят, других обязательных проверок нет.

Шаг 4 меняет настройки репозитория, его выполняет владелец по отдельному решению. Если на шаге 3 новые проверки не проходят, ruleset не меняют.

Сверка действующего ruleset:

1. `GET /repos/SlavaPush/vibe-studio/rulesets` возвращает `id` ruleset `main`.
2. `GET /repos/SlavaPush/vibe-studio/rulesets/{id}` возвращает действующий ruleset.
3. Сравнить с `main.json` поля `name`, `target`, `enforcement`, `conditions`, `bypass_actors` и параметры всех правил. Служебные поля ответа (`id`, `node_id`, `_links`, `source`, `source_type`, `created_at`, `updated_at`, `current_user_can_bypass`) не сравниваются.

## Лицензии

Репозиторий и фабрика распространяются по лицензии MIT: `LICENSE`, `apps/factory/LICENSE`.

UI-библиотеки панелей. Версии и лицензии сверены с `package-lock.json` 21 декабря 2026.

| Библиотека | Где используется | Лицензия |
| --- | --- | --- |
| shadcn/ui | панель фабрики: компоненты скопированы в `apps/factory/web/src/components/ui/` | MIT |
| Radix Primitives (`radix-ui` 1.8.1) | панель фабрики: основа компонентов shadcn/ui | MIT |
| Tailwind CSS (4.3.3 в фабрике, 4.3.5 в QA Studio) | обе панели: стили | MIT |
| `class-variance-authority` 0.7.1 | панель фабрики: варианты компонентов | Apache-2.0 |
| `cn` 0.5.0 | панель фабрики: объединение классов | MIT |

Исходники Affect UI Pro в репозиторий не добавляются.

## Проверка отсутствия секретов

Перед каждым commit выполнить из корня репозитория:

1. Префиксы ключей Anthropic, OpenAI и Supabase:

   ```bash
   git grep -nE 'sk-ant-|sk-proj-|sb_secret_'
   ```

   Допустимы только шаблоны без значений: сама команда в этом `README.md`, регулярные выражения маскирования в `apps/factory/api/app/rework.py` и `apps/qa/runner/files.py`, описание очистки в `apps/factory/contracts/integrations.md` и синтетическое значение в `apps/qa/api/tests/test_generation.py`.

2. Закрытые ключи и файлы окружения. Обе команды должны вернуть пустой результат.

   ```bash
   git grep -nE 'BEGIN (RSA |EC )?PRIVATE KEY'
   git ls-files | grep -E '(^|/)\.env$|\.pem$'
   ```

3. Шаблоны `.env.example`: у ключей, паролей и строк подключения значение пустое. Команда должна вывести `0` для каждого файла.

   ```bash
   grep -cE '^(ANTHROPIC_API_KEY|OPENAI_API_KEY|RENDER_API_KEY|FACTORY_REGISTRY_URL|POSTGRES_PASSWORD|CHAT_STAGE_PASSWORD|CHAT_PROD_PASSWORD|FACTORY_DB_PASSWORD|REGISTRY_ADMIN_PASSWORD|QA_API_PASSWORD|QA_RUNNER_PASSWORD|QA_ANTHROPIC_API_KEY|QA_OPENAI_API_KEY|CHAT_ANTHROPIC_API_KEY|CHAT_OPENAI_API_KEY|REGISTRY_ADMIN_URL)=.+' apps/factory/.env.example infra/local/.env.example access/admin/.env.example
   ```

4. Личные данные: адреса почты в отслеживаемых файлах. Допустимы только служебные и тестовые адреса (`git@github.com`, адреса в тестовых данных и строках подключения локальной БД).

   ```bash
   git grep -hoE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' | sort -u
   ```

В репозиторий не входят закрытые материалы курса: доска, транскрипции занятий и планирующие документы проекта. Ключ GitHub App фабрики хранится вне репозитория (`GITHUB_APP_PRIVATE_KEY_PATH`).
