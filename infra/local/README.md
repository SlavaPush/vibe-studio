# Локальный стенд

Стенд запускает в Docker PostgreSQL 17, два экземпляра чата из одного образа и Caddy. Caddy принимает HTTPS и передаёт запросы чатам и API Factory. API Factory работает процессом на Mac. Стенд нужен только для разработки. Рабочая версия Factory размещена на [сервере](../server/README.md), рабочие версии чата на Render.

| Сервис | Адрес | Напрямую, без HTTPS | Роль и схема в базе |
|---|---|---|---|
| `stage` | `https://stage.test` | `http://127.0.0.1:8002` | `chat_stage` |
| `prod` | `https://prod.test` | `http://127.0.0.1:8004` | `chat_prod` |
| Factory | `https://vibe.test/factory/` | API `http://127.0.0.1:8001`, процесс на Mac | `factory`, только функции реестра |
| `postgres` | нет | `127.0.0.1:5432`, база `vibe` | Администратор `postgres` |

Прямые адреса нужны только для диагностики, войти в чат и Factory через них нельзя.

Нужны Docker, [`mkcert`](https://github.com/FiloSottile/mkcert) и репозиторий `vibe-chat-app` рядом с `vibe-studio`. Docker Desktop нужно около 8 ГБ памяти. Все команды выполняются из каталога `infra/local`.

## Подготовка

1. Создать файл `.env`. Git его не отслеживает.

   ```fish
   cp .env.example .env
   ```

2. Вписать в `.env` пять разных паролей для ролей PostgreSQL. Используйте переменные `POSTGRES_PASSWORD`, `CHAT_STAGE_PASSWORD`, `CHAT_PROD_PASSWORD`, `REGISTRY_ADMIN_PASSWORD` и `FACTORY_DB_PASSWORD`. `REGISTRY_ADMIN_PASSWORD` задаёт пароль роли `registry_admin`, под ней подключается админка. `FACTORY_DB_PASSWORD` задаёт пароль роли `factory`, под ней Factory подключается к реестру по `FACTORY_REGISTRY_URL`. Пароль входит в строку подключения, поэтому допустимы только латинские буквы и цифры. Пароль можно создать командой:

   ```fish
   openssl rand -hex 24
   ```

3. Собрать образ чата. Скрипт берёт из `vibe-chat-app` файлы commit, который указан в `CHAT_SHA`, и записывает этот SHA в образ. Если в `apps/chat` есть изменения вне commit, сборка останавливается с ошибкой.

   ```fish
   ./build-chat.sh
   ```

4. Подготовить базу. Команда запускает PostgreSQL, создаёт роли и схемы чатов и [реестра доступа](#реестр-доступа), выполняет миграции реестра. Её можно выполнять повторно, данные сохраняются.

   ```fish
   docker compose run --rm prepare-db
   ```

   Ошибка `password authentication failed for user "postgres"` означает, что том `qa-stand_postgres-data` создан с другим `POSTGRES_PASSWORD`. Нужно вернуть в `.env` прежний пароль или удалить данные стенда и [начать с чистой базы](#запуск-с-чистой-базой).

5. Один раз добавить имена в `/etc/hosts`. Команда запросит пароль администратора Mac.

   ```fish
   echo '127.0.0.1 stage.test prod.test vibe.test' | sudo tee -a /etc/hosts
   ```

6. Создать сертификаты. Скрипт кладёт в `certs/caddy` сертификат и ключ имён `stage.test`, `prod.test` и `vibe.test`, а в `certs/rootCA.pem` открытый корневой сертификат `mkcert`. Закрытый ключ корневого сертификата остаётся в каталоге `mkcert -CAROOT` и в стенд не копируется. Git каталог `certs` не отслеживает.

   ```fish
   ./create-certs.sh
   ```

   Система должна доверять корневому сертификату `mkcert`. На новом компьютере это один раз настраивает команда `mkcert -install`.

## Запуск и остановка

Запустить стенд и дождаться готовности:

```fish
docker compose up -d --wait
```

Остановить, данные сохраняются:

```fish
docker compose down
```

После изменения `Caddyfile` или `compose.yaml` пересоздать только Caddy:

```fish
docker compose up -d --wait --no-deps --force-recreate caddy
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
curl -i https://stage.test/healthz
curl -i https://stage.test/api/version
curl -i https://stage.test/api/models
```

Для `prod` нужен адрес `https://prod.test`. В ответе `/api/version` поле `commit` равно `CHAT_SHA`, поле `version` содержит его первые семь символов. Поле `instance` меняется при каждом запуске контейнера: после команды ниже оно станет другим у `stage` и останется прежним у `prod`.

```fish
docker compose restart stage
```

Название среды есть в HTML главной страницы и видно рядом с версией после входа:

```fish
curl -s https://stage.test/ | grep app-environment
```

Чат принимает изменения данных только со своего адреса. Первая команда возвращает `401`: адрес разрешён, код неверный. Вторая возвращает `403`.

```fish
curl -s -o /dev/null -w '%{http_code}\n' https://stage.test/api/demo-session -H 'Origin: https://stage.test' --json '{"code":"wrong"}'
curl -s -o /dev/null -w '%{http_code}\n' https://stage.test/api/demo-session -H 'Origin: https://prod.test' --json '{"code":"wrong"}'
```

Обе команды ниже должны завершиться ошибкой `permission denied for schema`:

```fish
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT count(*) FROM chat_prod.runs'
docker compose exec postgres psql -U chat_prod -d vibe -c 'SELECT count(*) FROM chat_stage.runs'
```

Маршруты Caddy проверяет `test_caddy.py`. Тест запускает собственный контейнер с образом Caddy из `compose.yaml`, образ не загружает и работает только в Docker Desktop:

```fish
uv run --no-project --python 3.12 python -B -m unittest test_caddy
```

## Реестр доступа

Команда `prepare-db` создаёт реестр учётных записей и реестр сред по [контракту доступа](../../access/contracts/access.md). Миграции лежат в `access/migrations` и подключаются в контейнер подготовки только для чтения.

| Схема | Что хранит |
|---|---|
| `access` | Учётные записи, сеансы панели Factory, роли приложений, журнал, признак платных операций, учёт миграций |
| `environments` | Версии сред `stage` и `prod`, обращения к `stage` |

| Роль | Вход на стенде | Назначение |
|---|---|---|
| `registry_owner` | нет | Владеет обеими схемами, их таблицами и функциями. Миграции выполняются под ней |
| `registry_admin` | есть, пароль `REGISTRY_ADMIN_PASSWORD` | [Админка](../../access/admin/README.md) |
| `chat_stage`, `chat_prod` | есть | Чаты |
| `factory` | есть при непустом `FACTORY_DB_PASSWORD` | Factory |

Таблицы обеих схем закрыты для всех ролей, кроме `registry_owner`. Остальные роли вызывают только функции из [таблицы прав](../../access/contracts/access.md#роль-и-функции).

Повторный запуск не меняет роли, схемы, права и данные. Исключение одно: PostgreSQL при каждой команде `ALTER ROLE … PASSWORD` создаёт новую соль SCRAM. Поэтому сохранённый хеш пароля ролей с правом входа меняется, а сам пароль остаётся прежним.

Проверка прав под ролью `chat_stage`. Первая команда выводит `t`: функция разрешена. Вторая завершается ошибкой `permission denied for table accounts`, третья ошибкой `permission denied for schema environments`.

```fish
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT access.paid_operations_allowed()'
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT count(*) FROM access.accounts'
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT * FROM environments.current()'
```

Тесты реестра запускают собственный контейнер PostgreSQL 17 и не обращаются к базе стенда. Команда приведена в [контракте доступа](../../access/contracts/access.md#общие-примеры-проверки-пароля).

## Factory на `vibe.test`

Caddy передаёт все запросы `/factory/…` в API Factory на порт `8001`. Сборку панели выдаёт сам API.

1. Собрать панель из каталога `apps/factory/web` командами `npm ci` и `npm run build`.
2. Задать в `apps/factory/.env` переменные:

   ```dotenv
   FACTORY_ALLOWED_HOSTS=vibe.test
   FACTORY_ALLOWED_ORIGINS=https://vibe.test
   FACTORY_WEB_DIST_DIR=../web/dist
   TRUST_PROXY_HEADERS=true
   PROXY_HOPS=1
   ```

3. Запустить API по [инструкции Factory](../../apps/factory/README.md#запуск-локально) и открыть `https://vibe.test/factory/`. Путь `FACTORY_WEB_DIST_DIR` указан от каталога `apps/factory/api`.

Если API Factory не запущен, Caddy отвечает на `/factory/…` кодом `502`.

`TRUST_PROXY_HEADERS=true` и `PROXY_HOPS=1` нужны для ограничения частоты входа: API берёт адрес клиента из последнего элемента `X-Forwarded-For`, который записывает Caddy.

Выпуск чата на локальном стенде не настроен: стенд не подменяет Render. Версии `stage` и `prod` меняет владелец по разделу [«Новая сборка чата»](#новая-сборка-чата).

## Как устроен HTTPS

- Для входа нужен HTTPS: cookie передаются только по защищённому соединению.
- Caddy опубликован только на `127.0.0.1:443`. Порт `80` он не слушает, поэтому адрес нужно вводить с `https://`.
- Caddy отвечает `421`, если имя в TLS и заголовок `Host` не совпадают. Интерфейс администрирования выключен, поэтому новые сертификаты вступают в силу после `docker compose restart caddy`.
- Caddy записывает адрес клиента в `X-Forwarded-For` и отбрасывает значение, которое прислал клиент. Чат берёт адрес из этого заголовка, потому что задана переменная `TRUST_PROXY_HEADERS`. Без неё ограничение частоты входа было бы общим для всех участников. Прямые порты `8001`, `8002` и `8004` обходят Caddy, через них приложения принимают и поддельный заголовок. Не публикуйте эти порты.
- Docker Desktop передаёт все запросы с Mac от одного адреса, поэтому у браузеров на Mac ограничение частоты входа общее.
- На `vibe.test` Caddy передаёт запросы `/factory/…` на `host.docker.internal:8001` и снимает с пути префикс `/factory`. Параметры запроса и заголовки `Host` и `Origin` не меняются. С путей `/` и `/factory` Caddy перенаправляет на `/factory/`, на остальные пути отвечает `404`. Порт задаёт переменная `FACTORY_API_PORT`. Поток событий Caddy передаёт без буферизации.
- Docker Desktop направляет `host.docker.internal` на `127.0.0.1` Mac, поэтому API не нужно слушать сетевые адреса. На Linux такой маршрут не работает, поэтому на сервере Caddy установлен как служба и обращается к `127.0.0.1` напрямую.
- Сертификаты действуют 27 месяцев. Чтобы создать новые, нужно повторить `./create-certs.sh` и перезапустить Caddy.

## Новая сборка чата

1. Сохранить изменения чата в commit.
2. Записать его полный SHA в `CHAT_SHA` файла `.env`.
3. Выполнить `./build-chat.sh` и `docker compose up -d --wait`.
4. Зарегистрировать новую версию в реестре сред командой `env` [админки](../../access/admin/README.md#команда-env). Команды выполняются из каталога `vibe-studio`.

   ```fish
   set chat_sha (sed -n 's/^CHAT_SHA=//p' infra/local/.env)
   ./access/admin/admin.py env stage https://stage.test $chat_sha --ca-file infra/local/certs/rootCA.pem
   ./access/admin/admin.py env prod https://prod.test $chat_sha --ca-file infra/local/certs/rootCA.pem
   ```

В `.env.example` указан SHA последней проверенной сборки.

## Ограничения

- Имя проекта Docker `qa-stand`, порты и том одинаковы во всех копиях репозитория, поэтому на компьютере работает один стенд. Имя сохранено, чтобы не потерять том `qa-stand_postgres-data`. Команды `up` и `down` из другой копии меняют действующий стенд, а `down -v` удаляет его данные.
- Войти в чат по HTTP нельзя: cookie передаются только по HTTPS.
- Ключи моделей, Supabase и Render в контейнеры не передаются. Переменная `RENDER_GIT_COMMIT` содержит только SHA и записана в образ при сборке, из неё чат получает версию. `APP_ENVIRONMENT` задаёт `compose.yaml`.
- Если собрать образ командой `docker build` без `--build-arg RENDER_GIT_COMMIT=…`, чат сообщает `version` `dev` и `commit` `null`. Такая сборка не подтверждена.
- PostgreSQL для разработки чата из `vibe-chat-app/apps/chat/infra` использует тот же порт `5432`. Перед её запуском нужно остановить стенд.
- Тесты чата очищают таблицы, поэтому базу стенда в `TEST_DATABASE_URL` указывать нельзя.
- Новый пароль роли чата вступает в силу после команд `prepare-db` и `up`. Новый пароль `registry_admin` и `factory` вступает в силу после команды `prepare-db`. `POSTGRES_PASSWORD` применяется только при создании тома.
- Стенд проверен в Docker Desktop на Mac и для сервера Linux не предназначен. Для сервера есть [отдельные файлы](../server/README.md).
