# vibe-studio

Монорепозиторий двух приложений: публичного AI-чата и фабрики агентов, которая развивает этот чат.

Публичный чат: https://elbrus-vibe-chat.onrender.com. Вход — по личному коду участника. Демонстрационные запросы для защиты — [docs/demo.md](docs/demo.md).

## Состав

| Каталог | Назначение | Документация |
| --- | --- | --- |
| `apps/chat/` | `vibe-chat` — публичный AI-чат: отдельные диалоги участников, проверка каждого сообщения, маршрутизация по сложности, генерация изображений, постоянная история. FastAPI (`api/`), React + Vite (`web/`), контракт API (`contracts/`), Docker-образ и локальная PostgreSQL (`infra/`) | [apps/chat/README.md](apps/chat/README.md) |
| `apps/factory/` | Фабрика агентов: приём задач участников, роли на LangGraph, проверки и выпуск изменений чата. FastAPI + LangGraph (`api/`), панель React + Vite (`web/`), контракты (`contracts/`), политики путей, команд и моделей (`policies/`), образ sandbox (`docker/sandbox/`). Фабрика ставит задачи в этот же монорепозиторий: клон в `apps/factory/workspace/vibe-studio`, worktree задачи со sparse checkout только `apps/chat/`, изменения только в `apps/chat/web/` | [apps/factory/README.md](apps/factory/README.md) |
| `access/` | Реестр учётных записей и сред в общей PostgreSQL: контракт, общие примеры проверки пароля и их тест. Миграции и админка появятся в `QA-1.2` и `QA-1.3` | [access/contracts/access.md](access/contracts/access.md) |
| `.github/workflows/ci.yml` | Общий CI для всех приложений | — |
| `.github/workflows/factory-paths.yml` | Проверка путей веток задач фабрики `factory/*` | — |
| `.github/CODEOWNERS` | Владелец защищённых путей | — |

Запуск, переменные окружения и деплой каждого приложения описаны в его README.

## Запуск с нуля

Команды выполняются из корня репозитория. Каталог приложения задают параметры `uv --directory` и `npm --prefix`, поэтому команды работают в `bash`, `zsh` и `fish` без подоболочек. `npm` вызывается с `--noproxy registry.npmjs.org`: установка пакетов не зависит от настроенного прокси npm. Переменные окружения и подробности — в README приложений: [чат](apps/chat/README.md), [фабрика](apps/factory/README.md).

Требования:

- Python 3.12 и [uv](https://docs.astral.sh/uv/), Node 24, Docker;
- ключи Anthropic и OpenAI;
- для чата — проект Supabase с приватным bucket Storage для изображений;
- для выпуска из фабрики — GitHub App фабрики и ключ Render API. Без них фабрика принимает и выполняет задачи, но не открывает PR и не деплоит.

Клон:

```bash
git clone git@github.com:SlavaPush/vibe-studio.git
cd vibe-studio
```

### Чат

1. Создать `apps/chat/.env` по шаблону и заполнить ключи. Файл `.env` не попадает в Git.

   ```bash
   cp apps/chat/.env.example apps/chat/.env
   ```

2. Запустить локальную PostgreSQL. Схема БД применяется при старте API.

   ```bash
   docker compose -f apps/chat/infra/docker-compose.yml up -d
   ```

3. Проверить Storage. Скрипт создаёт приватный bucket `SUPABASE_STORAGE_BUCKET`, если его нет, и проверяет загрузку и подписанную ссылку. Без Storage текстовые ответы работают, генерация изображения завершается ошибкой.

   ```bash
   uv --directory apps/chat/api sync
   uv --directory apps/chat/api run python scripts/smoke_storage.py
   ```

4. Запустить API на порту `8001`:

   ```bash
   uv --directory apps/chat/api run uvicorn app.main:app --reload --port 8001
   ```

5. В другом терминале запустить интерфейс на `http://localhost:5173`:

   ```bash
   npm --prefix apps/chat/web ci --noproxy registry.npmjs.org
   npm --prefix apps/chat/web run dev
   ```

6. Создать код доступа в локальной БД. Скрипт печатает код один раз.

   ```bash
   uv --directory apps/chat/api run python scripts/access_codes.py add <метка>
   ```

7. Открыть `http://localhost:5173` и войти по коду.

### Фабрика

1. Создать `apps/factory/.env` по шаблону. Заполнить ключи и коды входа `FACTORY_ACCESS_CODE` и `FACTORY_ADMIN_CODE`. Без кодов вход в панель запрещён.

   ```bash
   cp apps/factory/.env.example apps/factory/.env
   ```

2. Проверить в `apps/factory/.env` значение `TARGET_REPO_URL=git@github.com:SlavaPush/vibe-studio.git`. Задать новый `WORKSPACE_DIR`: рабочая область прежнего репозитория `vibe-chat` не подходит.
3. Собрать образ sandbox. Без образа проверки задач завершаются ошибкой «Sandbox недоступен».

   ```bash
   docker build -t vibe-factory-sandbox:p4 apps/factory/docker/sandbox
   ```

4. Запустить API фабрики на `127.0.0.1:8001`. Состояние фабрики хранится в SQLite (`FACTORY_DATABASE_URL`, по умолчанию `apps/factory/api/factory.sqlite`).

   ```bash
   uv --directory apps/factory/api sync
   uv --directory apps/factory/api run --env-file ../.env uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001
   ```

5. В другом терминале запустить панель:

   ```bash
   npm --prefix apps/factory/web ci --noproxy registry.npmjs.org
   npm --prefix apps/factory/web run dev
   ```

6. Открыть `http://localhost:5173`, а не `http://127.0.0.1:5173`: cookie сеанса имеет атрибут `Secure`, Chrome принимает такую cookie по HTTP только для `localhost`.

Настройки GitHub App и Render для выпуска — раздел «PR фабрики» и «Очередь выпуска» в `apps/factory/README.md`.

### Чат и фабрика одновременно

Панель фабрики передаёт `/api` только на `127.0.0.1:8001` и занимает порт `5173` (`apps/factory/web/vite.config.ts`, `strictPort`). Поэтому фабрика остаётся на портах по умолчанию, а чат переносится на `8002` и `5174`:

| Приложение | API | Интерфейс |
| --- | --- | --- |
| Фабрика | `127.0.0.1:8001` | `http://localhost:5173` |
| Чат | `127.0.0.1:8002` | `http://localhost:5174` |

1. В `apps/chat/.env` задать `ALLOWED_ORIGINS=http://localhost:5174,http://127.0.0.1:5174`. Настройки чата сначала читаются из `.env`, затем из окружения, поэтому переменная окружения не перекрывает значение из файла.
2. Запустить API чата:

   ```bash
   uv --directory apps/chat/api run uvicorn app.main:app --reload --port 8002
   ```

3. Запустить интерфейс чата:

   ```bash
   API_PROXY_TARGET=http://127.0.0.1:8002 npm --prefix apps/chat/web run dev -- --port 5174
   ```

Если запущено одно приложение, используются порты по умолчанию.

## Проверки

Команды выполняются из корня репозитория. Это те же проверки, что в CI.

```bash
docker compose -f apps/chat/infra/docker-compose.yml up -d
(cd apps/chat/api && uv sync --locked && uv run pytest)
(cd apps/chat/web && npm ci && npm run lint && npm run test && npm run build)
docker build -f apps/chat/infra/Dockerfile -t vibe-chat:local apps/chat
(cd apps/factory/api && uv sync --locked && uv run pytest)
(cd apps/factory/web && npm ci && npm run lint && npm run test && npm run build)
docker build -t vibe-factory-sandbox:p4 apps/factory/docker/sandbox
docker run --rm -v "$PWD/apps/chat/web:/src:ro" -v "$PWD/apps/chat/contracts:/work/contracts:ro" vibe-factory-sandbox:p4 sandbox-smoke /src
(cd apps/factory/api && FACTORY_TEST_DOCKER=1 FACTORY_TEST_TARGET_REPO="$PWD/../../.." uv run pytest -m docker)
uvx --from actionlint-py actionlint .github/workflows/*.yml
```

Docker-тесты фабрики клонируют `FACTORY_TEST_TARGET_REPO` и берут его ветку `main`: локально проверяется `apps/chat` закоммиченной ветки `main`. PostgreSQL-тесты фабрики запускаются при заданной `FACTORY_TEST_POSTGRES_URL` (см. `apps/factory/README.md`).

Образ чата собирается с контекстом `apps/chat`: пути в `apps/chat/infra/Dockerfile` и `apps/chat/.dockerignore` заданы относительно этого каталога.

## CI

`.github/workflows/ci.yml` запускается при `push` в `main` и для каждого pull request, без фильтров путей. В нём проверки чата — интерфейса и сервера: с этапа `P5.4` фабрика меняет оба (серверный контур). Job:

| Job | Проверка |
| --- | --- |
| `chat-api` | `uv sync --locked`, `uv run pytest` на PostgreSQL 16 |
| `chat-web` | `npm ci`, lint, тесты, сборка |
| `chat-containers` | сборка образа, запуск с PostgreSQL, `/healthz`, версия в `<meta name="app-version">`, `404` для неизвестного `/api/...`, процесс не от root |

`.github/workflows/full.yml` («Full CI») запускается только вручную (`workflow_dispatch`, кнопка «Run workflow» в разделе Actions) и не входит в обязательные проверки. Те же команды выполняются локально перед изменением фабрики:

| Job | Проверка |
| --- | --- |
| `factory-api` | `uv run pytest` фабрики на SQLite и PostgreSQL 17 |
| `factory-web` | `npm ci`, lint, тесты, сборка панели фабрики |
| `factory-sandbox` | сборка образа sandbox, `sandbox-smoke` на `apps/chat/web` того же checkout, `pytest -m docker` с `FACTORY_TEST_TARGET_REPO`, указывающим на этот checkout; ветка `main` создаётся на проверяемом commit |

Тесты QA, слитые в `main`, по-прежнему выполняет сама фабрика: критический E2E итогового commit перед выпуском. С серверным контуром (`P5.4`) `chat-api` — обязательная проверка: после push владелец добавляет `chat-api` в ruleset `main` на GitHub (раздел «Ruleset `main`»).

`.github/workflows/factory-paths.yml` — проверка путей веток задач фабрики. Событие `pull_request_target`, job `factory-paths` выполняется только для веток `factory/*`. Checkout базовой ветки без `ref` и с `persist-credentials: false`, объекты head PR получаются `git fetch` только как данные, код из head не выполняется. Скрипт фабрики `apps/factory/api/scripts/check_branch.py` из базовой ревизии проверяет каждый изменённый путь по политике `apps/factory/policies/paths.yaml`, режимы файлов, двоичное содержимое и комментарии отключения lint и TypeScript, разделы манифестов зависимостей и добавочность `apps/chat/api/app/schema.sql`. Права `contents: read`, секретов нет. Пути серверной зоны чата, включая тесты чата, допускаются (серверный контур), фабрика, CI, инфраструктура, Dockerfile, `.env*`, `*.spec.*` и конфигурации сборки отклоняются.

## CODEOWNERS

`.github/CODEOWNERS` назначает владельца `@SlavaPush` для фабрики, серверной части, контракта и инфраструктуры чата, CI, manifest и lock-файлов, клиента API и mock-данных интерфейса, селектора модели `ModelSelector.tsx`, конфигураций сборки и lint, а также тестов. Поэтому PR серверного контура фабрики сливается только после одобрения владельца. Изменения остальных файлов интерфейса чата не требуют одобрения владельца. Правило действует, когда в настройках репозитория включено обязательное одобрение владельцев кода: его включает ruleset `main`.

## Ruleset `main`

`.github/rulesets/main.json` — определение ruleset ветки по умолчанию (`~DEFAULT_BRANCH`) в формате импорта GitHub, `enforcement: active`.

Ruleset требует:

- запрет удаления ветки (`deletion`) и force push (`non_fast_forward`);
- изменения только через pull request: 0 обязательных одобрений, одобрение владельца кода по `.github/CODEOWNERS` для файлов с владельцем, снятие прежних одобрений после нового push;
- успешные обязательные проверки `chat-api`, `chat-web`, `chat-containers` и `factory-paths` от GitHub Actions (`integration_id: 15368`), без требования актуальной базы. Статус с тем же именем от другого приложения или пользователя не засчитывается. Для веток не `factory/*` job `factory-paths` пропускается, GitHub считает пропуск успехом.

Обходит ruleset только роль администратора репозитория (`RepositoryRole`, `actor_id: 5`, `bypass_mode: always`): владелец может выполнять push в `main` напрямую. GitHub App фабрики в списке обхода нет: фабрика не может отправить commit в `main` и слить PR в обход правил.

Тест фабрики `apps/factory/api/tests/test_ruleset.py` сверяет `main.json` с workflow: имена обязательных проверок равны id job в `.github/workflows/*.yml`. При добавлении или переименовании job обновите `main.json` и ruleset на GitHub.

Как применить:

1. Settings → Rules → Rulesets → New ruleset → Import a ruleset.
2. Выбрать файл `.github/rulesets/main.json` и сохранить.

Если импорт не принимает файл, задайте те же значения вручную.

Как сверить:

1. `GET /repos/SlavaPush/vibe-studio/rulesets` возвращает `id` ruleset `main`.
2. `GET /repos/SlavaPush/vibe-studio/rulesets/{id}` возвращает действующий ruleset.
3. Сравнить с `main.json` поля `name`, `target`, `enforcement`, `conditions`, `bypass_actors` и параметры всех правил. Служебные поля ответа (`id`, `node_id`, `_links`, `source`, `source_type`, `created_at`, `updated_at`, `current_user_can_bypass`) не сравниваются.

## Лицензии

Репозиторий и оба приложения распространяются по лицензии MIT: `LICENSE`, `apps/chat/LICENSE`, `apps/factory/LICENSE`.

UI-библиотеки интерфейсов. Лицензии сверены с `package.json` установленных пакетов 25 октября 2026.

| Библиотека | Где используется | Лицензия |
| --- | --- | --- |
| shadcn/ui | чат и фабрика: компоненты скопированы в `web/src/components/ui/` | MIT |
| Radix Primitives (`radix-ui` 1.8.1) | чат и фабрика: основа компонентов shadcn/ui | MIT |
| assistant-ui (`@assistant-ui/react` 0.15.31) | чат: лента сообщений | MIT |
| lucide-react 1.61.0 | чат: иконки | ISC |
| Tailwind CSS 4.3.3 | чат и фабрика: стили | MIT |
| `tw-animate-css` | чат: анимации компонентов | MIT |
| `class-variance-authority` | чат и фабрика: варианты компонентов | Apache-2.0 |
| `cn` | чат и фабрика: объединение классов | MIT |

prompt-kit и Affect UI выбраны как допустимые библиотеки, но в текущем коде не используются. Исходники Affect UI Pro в репозиторий не добавляются.

## Проверка отсутствия секретов

Перед каждым commit выполнить из корня репозитория:

1. Префиксы ключей Anthropic, OpenAI и Supabase:

   ```bash
   git grep -nE 'sk-ant-|sk-proj-|sb_secret_'
   ```

   Допустимые совпадения — только шаблоны без значений: сама команда в этом `README.md`, комментарий в `apps/chat/.env.example`, регулярное выражение фильтра вывода в `apps/chat/api/app/policy.py` и тестовое значение в `apps/chat/api/tests/test_models.py`.

2. Закрытые ключи и файлы окружения. Обе команды должны вернуть пустой результат.

   ```bash
   git grep -nE 'BEGIN (RSA |EC )?PRIVATE KEY'
   git ls-files | grep -E '(^|/)\.env$|\.pem$'
   ```

3. Шаблоны `.env.example`: у ключей, строк подключения и кодов доступа значение пустое. Команда должна вывести `0` для каждого файла.

   ```bash
   grep -cE '^(ANTHROPIC_API_KEY|OPENAI_API_KEY|SUPABASE_SECRET_KEY|DATABASE_URL_SUPABASE|RENDER_API_KEY|QUOTA_SALT|FACTORY_ACCESS_CODE|FACTORY_ADMIN_CODE|VIBE_ACCESS_CODE)=.+' apps/chat/.env.example apps/factory/.env.example
   ```

4. Личные данные: адреса почты в отслеживаемых файлах. Допустимы только служебные и тестовые адреса (`git@github.com`, адреса в тестовых данных и строках подключения локальной БД).

   ```bash
   git grep -hoE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' | sort -u
   ```

В репозиторий не входят закрытые материалы курса: доска, транскрипции занятий и планирующие документы проекта. Ключ GitHub App фабрики хранится вне репозитория (`GITHUB_APP_PRIVATE_KEY_PATH`).
