# Локальный стенд QA Studio

Стенд запускает в Docker PostgreSQL 17 и два экземпляра чата из одного образа. Схема и назначение сред описаны в [документе об инфраструктуре](../../docs/qa-studio/INFRASTRUCTURE.md#локальный-запуск).

| Сервис | Адрес | Роль и схема в базе |
|---|---|---|
| `stage` | `http://127.0.0.1:8002` | `chat_stage` |
| `demo-a` | `http://127.0.0.1:8004` | `chat_demo_a` |
| `postgres` | `127.0.0.1:5432`, база `vibe` | Администратор `postgres` |

Нужны Docker и репозиторий `vibe-chat-app` рядом с `vibe-studio`. Все команды выполняются из каталога `infra/local`.

## Подготовка

1. Создать файл `.env`. Git его не отслеживает.

   ```fish
   cp .env.example .env
   ```

2. Вписать в `.env` три разных пароля. Пароль входит в строку подключения, поэтому допустимы только латинские буквы и цифры. Пароль можно создать командой:

   ```fish
   openssl rand -hex 24
   ```

3. Собрать образ чата. Скрипт берёт из `vibe-chat-app` файлы commit, который указан в `CHAT_SHA`, и записывает этот SHA в образ. Если в `apps/chat` есть изменения вне commit, сборка останавливается с ошибкой.

   ```fish
   ./build-chat.sh
   ```

4. Подготовить базу. Команда запускает PostgreSQL, создаёт роли и схемы. Её можно выполнять повторно, данные сохраняются.

   ```fish
   docker compose run --rm prepare-db
   ```

## Запуск и остановка

Запустить стенд и дождаться готовности:

```fish
docker compose up -d --wait
```

Остановить, данные сохраняются:

```fish
docker compose down
```

## Запуск с чистой базой

Первая команда удаляет том `qa-stand_postgres-data` со всеми данными стенда. Другие тома она не затрагивает.

```fish
docker compose down -v
docker compose run --rm prepare-db
docker compose up -d --wait
```

## Проверка

```fish
curl -i http://127.0.0.1:8002/healthz
curl -i http://127.0.0.1:8002/api/version
curl -i http://127.0.0.1:8002/api/models
```

Для `demo-a` нужен порт `8004`. В ответе `/api/version` поле `commit` равно `CHAT_SHA`, поле `version` содержит его первые семь символов. Поле `instance` меняется при каждом запуске контейнера: после команды ниже оно станет другим у `stage` и останется прежним у `demo-a`.

```fish
docker compose restart stage
```

Название среды есть в HTML главной страницы и видно рядом с версией после входа:

```fish
curl -s http://127.0.0.1:8002/ | grep app-environment
```

Обе команды ниже должны завершиться ошибкой `permission denied for schema`:

```fish
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT count(*) FROM chat_demo_a.runs'
docker compose exec postgres psql -U chat_demo_a -d vibe -c 'SELECT count(*) FROM chat_stage.runs'
```

## Новая сборка чата

1. Сохранить изменения чата в commit.
2. Записать его полный SHA в `CHAT_SHA` файла `.env`.
3. Выполнить `./build-chat.sh` и `docker compose up -d --wait`.

В `.env.example` указан SHA последней проверенной сборки.

## Ограничения

- Войти в чат по HTTP нельзя: cookie передаются только по HTTPS. Поддержку HTTPS добавит `QA-0.7`.
- Ключи моделей, Supabase и Render в контейнеры не передаются. Переменная `RENDER_GIT_COMMIT` содержит только SHA и записана в образ при сборке, из неё чат получает версию. `APP_ENVIRONMENT` задаёт `compose.yaml`.
- Если собрать образ командой `docker build` без `--build-arg RENDER_GIT_COMMIT=…`, чат сообщает `version` `dev` и `commit` `null`. Такая сборка не подтверждена.
- PostgreSQL для разработки чата из `vibe-chat-app/apps/chat/infra` использует тот же порт `5432`. Перед её запуском нужно остановить стенд.
- Тесты чата очищают таблицы, поэтому базу стенда в `TEST_DATABASE_URL` указывать нельзя.
- Новый пароль роли чата вступает в силу после команд `prepare-db` и `up`. `POSTGRES_PASSWORD` применяется только при создании тома.
