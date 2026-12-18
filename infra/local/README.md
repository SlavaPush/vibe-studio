# Локальный стенд QA Studio

Стенд запускает в Docker PostgreSQL 17, два экземпляра чата из одного образа и Caddy, который принимает HTTPS и передаёт запросы чатам. Схема и назначение сред описаны в [документе об инфраструктуре](../../docs/qa-studio/INFRASTRUCTURE.md#локальный-запуск).

| Сервис | Адрес | Напрямую, без HTTPS | Роль и схема в базе |
|---|---|---|---|
| `stage` | `https://stage.test` | `http://127.0.0.1:8002` | `chat_stage` |
| `demo-a` | `https://demo-a.test` | `http://127.0.0.1:8004` | `chat_demo_a` |
| `postgres` | нет | `127.0.0.1:5432`, база `vibe` | Администратор `postgres` |

Прямые адреса нужны только для диагностики, войти в чат через них нельзя.

Нужны Docker, [`mkcert`](https://github.com/FiloSottile/mkcert) и репозиторий `vibe-chat-app` рядом с `vibe-studio`. Все команды выполняются из каталога `infra/local`.

## Подготовка

1. Создать файл `.env`. Git его не отслеживает.

   ```fish
   cp .env.example .env
   ```

2. Вписать в `.env` пять разных паролей: `POSTGRES_PASSWORD`, `CHAT_STAGE_PASSWORD`, `CHAT_DEMO_A_PASSWORD`, `REGISTRY_ADMIN_PASSWORD` и `QA_API_PASSWORD`. `REGISTRY_ADMIN_PASSWORD` задаёт пароль роли `registry_admin`, под ней подключается админка. `QA_API_PASSWORD` задаёт пароль роли `qa_api`, под ней подключается [API QA Studio](#api-и-панель-qa-studio). Пароль входит в строку подключения, поэтому допустимы только латинские буквы и цифры. Пароль можно создать командой:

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
   echo '127.0.0.1 stage.test demo-a.test office.test qa.test' | sudo tee -a /etc/hosts
   ```

6. Создать сертификаты. Скрипт кладёт в `certs/caddy` сертификат и ключ каждого имени, а в `certs/rootCA.pem` открытый корневой сертификат `mkcert`. Git каталог `certs` не отслеживает.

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

Для `demo-a` нужен адрес `https://demo-a.test`. В ответе `/api/version` поле `commit` равно `CHAT_SHA`, поле `version` содержит его первые семь символов. Поле `instance` меняется при каждом запуске контейнера: после команды ниже оно станет другим у `stage` и останется прежним у `demo-a`.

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
curl -s -o /dev/null -w '%{http_code}\n' https://stage.test/api/demo-session -H 'Origin: https://demo-a.test' --json '{"code":"wrong"}'
```

Обе команды ниже должны завершиться ошибкой `permission denied for schema`:

```fish
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT count(*) FROM chat_demo_a.runs'
docker compose exec postgres psql -U chat_demo_a -d vibe -c 'SELECT count(*) FROM chat_stage.runs'
```

## Реестр доступа

Команда `prepare-db` создаёт реестр учётных записей и реестр сред по [контракту доступа](../../access/contracts/access.md). Миграции лежат в `access/migrations` и подключаются в контейнер подготовки только для чтения.

| Схема | Что хранит |
|---|---|
| `access` | Учётные записи, роли приложений, журнал, признак платных операций, учёт миграций |
| `environments` | Версии сред `stage` и `demo-a` |

| Роль | Вход на стенде | Назначение |
|---|---|---|
| `registry_owner` | нет | Владеет обеими схемами, их таблицами и функциями. Миграции выполняются под ней |
| `registry_admin` | есть, пароль `REGISTRY_ADMIN_PASSWORD` | [Админка](../../access/admin/README.md) |
| `chat_stage`, `chat_demo_a` | есть | Чаты |
| `office` | нет | Офис, вход появится в `QA-5.3` |
| `qa_api` | есть, пароль `QA_API_PASSWORD` | [API QA Studio](#api-и-панель-qa-studio) |
| `qa_runner` | нет | Исполнитель QA, вход появится в `QA-2.4` |

Таблицы обеих схем закрыты для всех ролей, кроме `registry_owner`. Остальные роли вызывают только функции из [таблицы прав](../../access/contracts/access.md#роль-и-функции).

Стенд, подготовленный до появления реестра, обновляется так:

1. Добавить в `.env` строку `REGISTRY_ADMIN_PASSWORD=` с новым паролем. Без этой переменной любая команда `docker compose` в этом каталоге завершается ошибкой с её именем.
2. Выполнить подготовку. Том и данные чатов сохраняются, чаты перезапускать не нужно.

   ```fish
   docker compose run --rm prepare-db
   ```

Повторный запуск не меняет роли, схемы, права и данные. Исключение одно: PostgreSQL при каждой команде `ALTER ROLE … PASSWORD` создаёт новую соль SCRAM. Поэтому сохранённый хеш пароля ролей `chat_stage`, `chat_demo_a`, `registry_admin` и `qa_api` меняется, а сам пароль остаётся прежним.

Проверка прав под ролью `chat_stage`. Первая команда выводит `t`: функция разрешена. Вторая завершается ошибкой `permission denied for table accounts`, третья ошибкой `permission denied for schema environments`.

```fish
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT access.paid_operations_allowed()'
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT count(*) FROM access.accounts'
docker compose exec postgres psql -U chat_stage -d vibe -c 'SELECT * FROM environments.current()'
```

Тесты реестра запускают собственный контейнер PostgreSQL 17 и не обращаются к базе стенда. Команда приведена в [контракте доступа](../../access/contracts/access.md#общие-примеры-проверки-пароля).

## API и панель QA Studio

Команда `prepare-db` после реестра выполняет `prepare-qa.sql`. Сценарий создаёт роль `qa_owner` без права входа и схему `qa`, затем выполняет миграции из `apps/qa/api/migrations` под ролью `qa_owner`. Повторный запуск данные не меняет.

На стенде, подготовленном до появления схемы `qa`, нужно добавить в `.env` строку `QA_API_PASSWORD=` с новым паролем и выполнить `docker compose run --rm prepare-db`. Чаты перезапускать не нужно.

API и панель работают процессами на Mac. Маршрут `qa.test` появится в `QA-2.9`, до него панель открывается по адресу `http://127.0.0.1:5175`.

1. Запустить API из каталога `apps/qa/api`. Команда читает пароль из `infra/local/.env` и не выводит его.

   ```fish
   env PYTHONPATH=../../.. QA_ORIGIN=http://127.0.0.1:5175 DATABASE_URL="postgresql://qa_api:"(sed -n 's/^QA_API_PASSWORD=//p' ../../../infra/local/.env)"@127.0.0.1:5432/vibe" uv run --frozen --no-dev uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8003 --no-proxy-headers
   ```

2. Запустить панель из каталога `apps/qa/web`. Vite передаёт запросы `/api` на `127.0.0.1:8003`.

   ```fish
   npm run dev
   ```

3. Открыть `http://127.0.0.1:5175` и войти логином и паролем участника, которого создала [админка](../../access/admin/README.md).

Адрес `http://localhost:5175` не подходит: API сверяет `Host` и `Origin` с `QA_ORIGIN`. Cookie в этом режиме называется `qa_session`, без префикса `__Host-`.

Прокси Vite передаёт браузеру заголовки потока событий вместе с первой порцией данных. Поэтому надпись «Подключение к событиям…» сменяется на «События подключены.» с задержкой до 15 секунд, после первого `ping`. Напрямую API отдаёт заголовки сразу.

## Как устроен HTTPS

- Caddy опубликован только на `127.0.0.1:443`. Порт `80` он не слушает, поэтому адрес нужно вводить с `https://`.
- Caddy отвечает `421`, если имя в TLS и заголовок `Host` не совпадают. Интерфейс администрирования выключен, поэтому новый `Caddyfile` и новые сертификаты вступают в силу после `docker compose restart caddy`.
- Порты `8443` и `8444` есть только внутри сети Docker. На порту `8443` доступен только `stage.test`, на порту `8444` только `demo-a.test`. К ним подключается прокси [изолированного запуска](#как-устроена-изоляция).
- Caddy записывает адрес клиента в `X-Forwarded-For` и отбрасывает значение, которое прислал клиент. Чат берёт адрес из этого заголовка, потому что задана переменная `TRUST_PROXY_HEADERS`. Без неё ограничение частоты входа было бы общим для всех участников. Прямые порты `8002` и `8004` обходят Caddy, через них чат принимает и поддельный заголовок.
- Docker Desktop передаёт все запросы с Mac от одного адреса, поэтому у браузеров на Mac ограничение частоты входа общее.
- Сертификаты действуют 27 месяцев. Чтобы создать новые, нужно повторить `./create-certs.sh` и перезапустить Caddy.

## Новая сборка чата

1. Сохранить изменения чата в commit.
2. Записать его полный SHA в `CHAT_SHA` файла `.env`.
3. Выполнить `./build-chat.sh` и `docker compose up -d --wait`.
4. Зарегистрировать новую версию в реестре сред командой `env` [админки](../../access/admin/README.md#команда-env). Команда выполняется из каталога `vibe-studio`. Для `demo-a` нужен ещё `--base` с SHA сборки `B`.

   ```fish
   set chat_sha (sed -n 's/^CHAT_SHA=//p' infra/local/.env)
   ./access/admin/admin.py env stage https://stage.test $chat_sha --ca-file infra/local/certs/rootCA.pem
   ```

В `.env.example` указан SHA последней проверенной сборки.

## Запуск тестов в изоляции

Команда `run_attempt.py` один раз запускает все тесты из `vibe-chat-e2e` на среде `stage` или `demo-a` и проверяет, что всё это время работала ожидаемая сборка чата. Нужны запущенный стенд, `uv` и репозиторий `vibe-chat-e2e` рядом с `vibe-studio`.

1. Собрать образ с тестами. Скрипт берёт файлы из commit по полному SHA, изменения вне commit в образ не попадают. Для каждого SHA образ собирается один раз.

   ```fish
   set test_sha (git -C ../../../vibe-chat-e2e rev-parse HEAD)
   ./build-tests.sh $test_sha
   ```

2. Запустить тесты. Ожидаемый SHA чата здесь берётся из `CHAT_SHA`.

   ```fish
   set chat_sha (sed -n 's/^CHAT_SHA=//p' .env)
   ./run_attempt.py stage --chat-sha $chat_sha --test-sha $test_sha
   ```

Чтобы проверить `demo-a`, нужно указать её вместо `stage`. Другую среду, адрес, образ или команду передать нельзя. Если версия среды не совпала с ожидаемой, тесты не запускаются.

### Итог

Условия проверяются сверху вниз. В `attempt.json` записываются все причины, даже если итог определила первая.

| Итог | Когда |
|---|---|
| `stale` | `commit` не равен ожидаемому SHA или `instance` изменился |
| `blocked` | Версию не удалось прочитать или `commit` равен `null`. Нет образа или отчёта. Тесты пропущены или не выполнялись. Контейнер не запустился, истекло время или не хватило памяти. Запуск прерван |
| `failed` | Версия подтверждена, но хотя бы один тест не прошёл |
| `passed` | Версия подтверждена, все тесты прошли |

Код выхода равен нулю только для `passed`. Итог относится к одной попытке. Заключение по версии с повторной попыткой добавит `QA-4.2`.

### Файлы попытки

Каждая попытка пишет в новый каталог `attempts/<идентификатор>`. Git его не отслеживает.

| Файл | Содержание |
|---|---|
| `attempt.json` | Итог и причины, среда, ожидаемый SHA чата, SHA тестов, образ, версии Playwright и Chromium, все прочитанные версии среды со временем, ошибки тестов |
| `output.log` | Вывод Playwright |
| `proxy.log` | Адреса, к которым обращался контейнер, и решение прокси |
| `results/report.json` | Отчёт Playwright |
| `results/artifacts` | Снимок и trace теста с ошибкой |

Показать последнюю попытку:

```fish
jq 'del(.versions)' (ls -td attempts/*/ | head -1)attempt.json
```

Содержимое `output.log`, `results` и текст ошибок в `attempt.json` создаёт тест и проверяемая страница. Это недоверенные данные. В `error-context.md`, который Playwright сохраняет при ошибке, есть готовый промпт для модели, выполнять его нельзя.

### Как устроена изоляция

- Контейнер с тестом подключён только к отдельной сети Docker без выхода наружу. Сеть создаётся с параметром `gateway_mode_ipv4=isolated`, поэтому у хоста нет в ней адреса.
- Из этой сети доступен только прокси `proxy.mjs`. Он подключён и к сети стенда, но разрешает только `CONNECT` к порту `443` выбранной среды. На остальные запросы прокси отвечает `403`, в том числе после перенаправления.
- Прокси не видит имя внутри TLS, поэтому соединяется не с общим портом `443` Caddy, а с портом выбранной среды: `8443` для `stage`, `8444` для `demo-a`. На этом порту Caddy не обслуживает вторую среду.
- Сертификат проверяют и Chromium, и запросы `request`. Контейнер получает открытый файл `certs/rootCA.pem`, перед тестами его добавляет в доверенные `entrypoint.sh` из `vibe-chat-e2e`.
- Контейнер работает от пользователя `1001` без capabilities, корневая файловая система доступна только для чтения. Пределы: 2 процессора, 2 ГБ памяти, 512 процессов, 5 минут.
- Из файлов Mac контейнеру доступны каталог `results` этой попытки и `certs/rootCA.pem` только для чтения. Ключи, `.env` и Docker socket в контейнер не передаются.
- Изоляция Chromium включена. Для неё нужен `seccomp.json`: это [стандартный профиль Docker 29.8.2](https://github.com/moby/moby/blob/docker-v29.8.2/vendor/github.com/moby/profiles/seccomp/default.json) и три правила в конце. Они разрешают `clone` с новыми user, PID и network namespaces, `unshare` только для user namespace и `chroot`.

После завершения, ошибки и Ctrl+C контейнеры и сеть попытки удаляются. Если команду завершил `kill -9`, они остаются. Удалить их можно по метке, когда другие попытки не выполняются:

```fish
docker ps -aq --filter label=vibe.qa.attempt | xargs docker rm -f
docker network ls -q --filter label=vibe.qa.attempt | xargs docker network rm
```

### Проверка самой команды

Нужны Node.js и `openssl`. Docker и стенд не используются.

```fish
uv run --no-project --python 3.12 -m unittest
```

## Ограничения

- Имя проекта Docker, порты и том одинаковы во всех копиях репозитория, поэтому на компьютере работает один стенд. Команды `up` и `down` из другой копии меняют действующий стенд, а `down -v` удаляет его данные.
- Войти в чат по HTTP нельзя: cookie передаются только по HTTPS.
- Ключи моделей, Supabase и Render в контейнеры не передаются. Переменная `RENDER_GIT_COMMIT` содержит только SHA и записана в образ при сборке, из неё чат получает версию. `APP_ENVIRONMENT` задаёт `compose.yaml`.
- Если собрать образ командой `docker build` без `--build-arg RENDER_GIT_COMMIT=…`, чат сообщает `version` `dev` и `commit` `null`. Такая сборка не подтверждена.
- PostgreSQL для разработки чата из `vibe-chat-app/apps/chat/infra` использует тот же порт `5432`. Перед её запуском нужно остановить стенд.
- Тесты чата очищают таблицы, поэтому базу стенда в `TEST_DATABASE_URL` указывать нельзя.
- Новый пароль роли чата вступает в силу после команд `prepare-db` и `up`. Новый пароль `registry_admin` вступает в силу после команды `prepare-db`. `POSTGRES_PASSWORD` применяется только при создании тома.
- Размер файлов в `results` не ограничен, каталоги `attempts` автоматически не удаляются. Ограничение диска добавит `QA-2.5`, срок хранения `QA-2.7`.
- Запуск тестов проверен только в Docker Desktop. На Linux каталог `results` должен быть доступен для записи пользователю `1001`.
