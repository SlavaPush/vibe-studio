# Контракт доступа

Документ описывает реестр учётных записей и реестр сред в общей базе PostgreSQL 17: таблицы, функции, роли, журнал, правила входа и проверки сеанса в чате, фабрике и QA Studio. Требования и решения владельца изложены в [описании доступа](../../docs/qa-studio/ACCESS.md). Здесь записано, как их реализовать.

## Назначение и состояние

Контракт описывает будущее состояние. В чате вход по логину и паролю реализован в `QA-1.4`, его действующий контракт: файл `apps/chat/contracts/api.md` в репозитории `vibe-chat-app`. В фабрике вход по логину и паролю реализован в `QA-5.3`, его действующий контракт: [контракт фабрики](../../apps/factory/contracts/api.md). Проверки этих контрактов разбирают только блоки с метками `<!-- example: … -->` и `<!-- enum: … -->`. В этом документе таких меток нет. Каждый блок `json` этого документа разбирает тест [`test_contract_examples.py`](../tests/test_contract_examples.py).

Подэтап, который переносит операцию в действующий контракт, в том же изменении удаляет её из раздела [«Будущие запросы и ответы приложений»](#будущие-запросы-и-ответы-приложений) и ставит ссылку.

| Подэтап | Что реализует по этому документу |
|---|---|
| `QA-1.2` | Роли, схемы `access` и `environments`, таблицы, функции приложений, админки и реестра сред, права, тесты прав на отдельном экземпляре PostgreSQL |
| `QA-1.3` | Админка: генерация пароля, хеш, команды `create`, `reset`, `suspend`, `resume`, `revoke`, `list`, `log`, `paid`, `env` |
| `QA-1.4` | Вход в чат, проверка сеанса и статуса, SSE, ограничение частоты, журнал, удаление входа по кодам |
| `QA-1.5` | Номер приостановки и признак платных операций в заданиях чата |
| `QA-2.1` | Вход QA Studio по этому документу, путь операции и cookie |
| `QA-2.2` | Вход и проверка статуса в API QA Studio, настройки доверенного прокси |
| `QA-2.4` | Функции тестовых пользователей и права на них, фикстура входа, квоты тестового пользователя в чате |
| `QA-5.3` | Вход в фабрику, профиль по `account_id`, проверка SSE раз в 5 секунд, настройки доверенного прокси |
| `QA-5.8` | Запись фабрики в реестр сред, проверка обращений к `stage` при регистрации админкой |
| `QA-7.0a` | Общий сеанс панелей Factory и QA Studio: таблица `access.sessions` и три функции. Общий учёт попыток входа: таблица `access.login_attempts` и две функции |
| `QA-8.1` | Проверки внешней базы из раздела [«Внешняя база»](#внешняя-база) |

## Размещение

| Путь в `vibe-studio` | Что лежит |
|---|---|
| `access/contracts/access.md` | Этот документ |
| `access/contracts/password-examples.json` | Общие примеры проверки пароля и нормализации логина |
| `access/tests/test_contract_examples.py` | Проверка примеров, блоков `json` этого документа и копии в `vibe-chat-app` |
| `access/tests/test_passwords.py` | Проверка модуля паролей на примерах `password-examples.json` |
| `access/tests/test_registry.py` | Тесты ролей, функций, ограничений и команды подготовки на отдельном экземпляре PostgreSQL 17 |
| `access/tests/test_admin.py` | Тесты команд админки на отдельном экземпляре PostgreSQL 17 и локальном HTTPS-сервере |
| `access/passwords.py` | Модуль паролей: генерация, хеш, проверка, нормализация логина |
| `access/migrations/migrate.sql` | Сценарий `psql`: таблица учёта `access.migrations` и применение каждой непримененной миграции |
| `access/migrations/0001_access.sql` | Схема `access`: таблицы, функции приложений и админки, права |
| `access/migrations/0002_environments.sql` | Схема `environments`: таблица `versions`, функции `current` и `register`, права |
| `access/migrations/0003_test_users.sql` | Функции `access.create_test_user` и `access.revoke_test_user`, права роли `qa_runner` |
| `access/migrations/0008_panel_sessions.sql` | Таблицы `access.sessions` и `access.login_attempts`, функции сеанса панелей и учёта попыток входа, права ролей `factory` и `qa_api` |
| `access/migrations/0009_prod_rename.sql` | Перевод базы, где вторая среда называлась `demo-a`, в `prod`. На новой базе ничего не меняет |
| `access/migrations/0010_prod_factory.sql` | Разрешение роли `factory` записывать версии среды `prod` |
| `access/admin/admin.py` | Админка: терминальная программа владельца. [Инструкция](../admin/README.md) |
| `access/admin/admin.py.lock` | Зафиксированные версии зависимостей админки |

Роли, схемы и права создаёт команда подготовки базы [`infra/local/prepare-db.sql`](../../infra/local/prepare-db.sql). `QA-1.2` дополняет её. Команда запускается вручную, а не при старте приложений. Она выполняет `access/migrations/migrate.sql` под ролью `registry_owner`. Новая миграция добавляет файл и блок в `migrate.sql`. Повторный запуск не меняет состояние базы. Исключение одно: команда `ALTER ROLE … PASSWORD` для ролей с `LOGIN` выполняется при каждом запуске, и PostgreSQL создаёт новую соль SCRAM в сохранённом хеше пароля. Пароль при этом остаётся прежним.

## Пароль и хеш

Параметры `scrypt`:

| Параметр | Значение |
|---|---|
| `N` | `16384`, в записи хеша `ln=14` |
| `r` | `8` |
| `p` | `5` |
| Длина ключа | 32 байта |
| Соль | 16 байт из `secrets.token_bytes(16)` |
| Память | около 16,8 МиБ, предел OpenSSL по умолчанию 32 МиБ, параметр `maxmem` не нужен |

Это вариант OWASP с 16 МиБ памяти. Вычисление занимает около 0,14 секунды.

Формат хранения:

```text
$scrypt$ln=14,r=8,p=5$<соль>$<ключ>
```

Соль и ключ записаны в Base64 по RFC 4648 с алфавитом `A–Z a–z 0–9 + /`, без `=`. Соль занимает 22 символа, ключ 43 символа. Строка хеша должна целиком совпадать с шаблоном:

```text
\$scrypt\$ln=14,r=8,p=5\$[A-Za-z0-9+/]{21}[AQgw]\$[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]
```

Последний символ соли и ключа ограничен. У одного значения байтов поэтому одна запись. В Python шаблон применяется через `re.fullmatch`. В PostgreSQL оператор `~` ищет совпадение в любой части строки. Поэтому в ограничении `CHECK` и в функциях шаблон обрамляется якорями `\A` и `\Z`:

```sql
password_hash ~ '\A\$scrypt\$ln=14,r=8,p=5\$[A-Za-z0-9+/]{21}[AQgw]\$[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]\Z'
```

Строка с другими параметрами, другой длиной, другим алгоритмом, префиксом, суффиксом, символом `=` или переводом строки отклоняется без вычисления. Смена параметров оформляется новой версией контракта.

Проверка пароля:

1. Строка хеша проверяется шаблоном через `re.fullmatch`. Без совпадения результат «неверно».
2. Соль и ключ декодируются из Base64 с добавлением `=` до длины, кратной четырём.
3. Пароль переводится в UTF-8 в том виде, в каком пришёл. Регистр не меняется, пробелы не удаляются, нормализация Unicode не выполняется.
4. `hashlib.scrypt` вычисляет ключ с параметрами из таблицы.
5. Ключи сравниваются через `hmac.compare_digest`.

```python
def verify(password: str, stored: str) -> bool:
    if not re.fullmatch(HASH_PATTERN, stored):
        return False
    salt, key = stored.split("$")[3:]
    actual = hashlib.scrypt(password.encode("utf-8"), salt=b64decode(salt), n=16384, r=8, p=5, dklen=32)
    return hmac.compare_digest(actual, b64decode(key))
```

Нормализации нет, потому что пароли создаёт только система. С нормализацией три реализации могли бы дать разный результат для одного пароля.

Пароль участника и тестового пользователя:

- 16 символов из алфавита `abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789`, каждый выбирается через `secrets.choice`.
- В алфавите 56 символов, энтропия около 93 бит. Символов `l`, `o`, `I`, `O`, `0`, `1` нет.
- Пароль участника создаёт админка, пароль тестового пользователя создаёт исполнитель QA. Генератор один и тот же.
- Хеш вычисляет Python в той же программе. Пароль в открытом виде в базу не передаётся никогда.

Пределы запроса входа:

- Поле `login` от 1 до 64 символов Unicode, поле `password` от 1 до 128.
- Значение вне границ, отсутствующее или лишнее поле дают `422 validation_error` в формате приложения до обращения к реестру. Ответ `422` зависит только от формы запроса и о записи ничего не сообщает.

В одном процессе приложения одновременно выполняется не больше двух вычислений `scrypt`. Запрос ждёт свободного места до 5 секунд. Если места нет, ответ `503 access_unavailable`.

## Логин

- Формат: `[a-z0-9][a-z0-9._-]{2,31}`, совпадение со всей строкой. В PostgreSQL: `login ~ '\A[a-z0-9][a-z0-9._-]{2,31}\Z'`.
- Перед поиском приложение вычисляет `login.strip().lower()`. Если результат подходит под формат, в `access.login_lookup` передаётся он. Иначе передаётся пустая строка.
- Строку неверного формата в базу передавать нельзя. JSON допускает символ `U+0000`, тип `text` PostgreSQL его не принимает, и вызов завершился бы ошибкой вместо `401`. Пустая строка даёт ноль строк, потому что записи с пустым логином нет. Число обращений к реестру и вычислений `scrypt` поэтому то же, что у неизвестного логина.
- Логин уникален среди всех записей навсегда, включая отозванные. Для новой выдачи после `revoke` нужен другой логин.
- Логин тестового пользователя: `test-` и 16 шестнадцатеричных символов. Его создаёт функция `access.create_test_user`. Логин участника с `test-` начинаться не может.
- `display_name` от 1 до 64 символов. Если админка его не передала, оно равно логину. Фабрика и QA Studio показывают его как имя автора и копируют в профиль при каждом входе.

Админка нормализует логин так же, как приложения, и передаёт в функции уже нормализованное значение.

## Роли и права

### Роли PostgreSQL

| Роль | Кто подключается | На стенде | Приложение в журнале |
|---|---|---|---|
| `registry_owner` | Никто. Владеет схемами `access` и `environments`, их таблицами и функциями | `NOLOGIN` | нет |
| `registry_admin` | Админка на Mac | `LOGIN` с `QA-1.2` | `admin` |
| `chat_stage` | Чат `stage`. Роль уже создаёт `prepare-db.sql` | `LOGIN` | `chat` |
| `chat_prod` | Чат `prod`. Роль уже создаёт `prepare-db.sql` | `LOGIN` | `chat` |
| `factory` | Фабрика | `LOGIN` при непустом `FACTORY_DB_PASSWORD` | `factory` |
| `qa_api` | API QA Studio | `NOLOGIN` до `QA-2.2` | `qa` |
| `qa_runner` | Исполнитель QA | `NOLOGIN` до `QA-2.4` | `qa_runner` |

Команда подготовки базы работает под ролью владельца базы: локально и в Supabase это `postgres`. Она создаёт роли и схемы, выполняет миграции под `registry_owner` и выдаёт права. Админка подключается ролью `registry_admin` и прав команды подготовки не имеет.

### Как функция узнаёт приложение

Все функции из [таблицы прав](#роль-и-функции) объявлены так:

```sql
CREATE FUNCTION access.login_lookup(p_login text)
RETURNS TABLE (account_id uuid, password_hash text, access_version integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$ … $$;
REVOKE ALL ON FUNCTION access.login_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION access.login_lookup(text) TO chat_stage, chat_prod, factory, qa_api;
```

- Объекты внутри функций названы с именем схемы.
- Создание функции, отзыв права у `PUBLIC` и выдача права выполняются в одной транзакции.
- Внутри функции `SECURITY DEFINER` значение `current_user` равно владельцу. Значение `session_user` остаётся ролью, которая открыла подключение.
- Функция читает `session_user` и находит строку в таблице `access.applications`. Параметра «приложение» у функций нет.
- Роль без строки в таблице или с приложением, которому функция не разрешена, получает исключение `42501`.
- Роли приложений не входят в другие роли. `SET SESSION AUTHORIZATION` им недоступна. `SET ROLE` значение `session_user` не меняет.

Строки `access.applications` вносит команда подготовки базы:

| `role_name` | `app` | `environment` |
|---|---|---|
| `chat_stage` | `chat` | `stage` |
| `chat_prod` | `chat` | `prod` |
| `factory` | `factory` | `NULL` |
| `qa_api` | `qa` | `NULL` |
| `qa_runner` | `qa_runner` | `NULL` |
| `registry_admin` | `admin` | `NULL` |

Приложение и среда события журнала берутся из строки роли. Для `qa_runner` среда события берётся из тестовой записи.

### Видимость записи

Правило одно для всех функций приложений, которые принимают логин или идентификатор записи:

| Запись | Кому видна |
|---|---|
| Участник | `chat_stage`, `chat_prod`, `factory`, `qa_api`, `qa_runner` |
| Тестовая запись среды `E` | Чат среды `E` и `qa_runner` |

Невидимая запись не отличается от несуществующей:

- `access.login_lookup` и `access.account_status` возвращают ноль строк;
- `access.login_finish` записывает отказ с причиной `unknown_login` без `account_id`;
- `access.record_logout` ничего не записывает.

Чат `stage` поэтому не получает хеш и статус тестовой записи `prod` и не записывает для неё событие, даже если знает её идентификатор. Фабрика и API QA тестовых записей не видят.

### Роль и функции

| Функция | `chat_*` | `factory` | `qa_api` | `qa_runner` | `registry_admin` | Подэтап |
|---|---|---|---|---|---|---|
| `access.login_lookup` | да | да | да | нет | нет | `QA-1.2` |
| `access.login_finish` | да | да | да | нет | нет | `QA-1.2` |
| `access.record_logout` | да | да | да | нет | нет | `QA-1.2` |
| `access.account_status` | да | да | да | да | нет | `QA-1.2` |
| `access.session_open`, `access.session_status`, `access.session_close` | нет | да | да | нет | нет | `QA-7.0a` |
| `access.login_begin`, `access.login_end` | нет | да | да | нет | нет | `QA-7.0a` |
| `access.paid_operations_allowed` | да | да | да | да | да | `QA-1.2` |
| `access.create_test_user`, `access.revoke_test_user` | нет | нет | нет | да | нет | `QA-2.4` |
| `access.admin_*` | нет | нет | нет | нет | да | `QA-1.2` |
| `environments.current` | нет | да | да | да | да | `QA-1.2` |
| `environments.register` | нет | да, только `stage` | нет | нет | да | `QA-1.2` |
| `environments.stage_queue` | нет | нет | да | да | нет | `QA-2.6` |
| `environments.take_stage`, `environments.renew_stage`, `environments.release_stage` | нет | нет | нет | да | нет | `QA-2.6` |

Права на схемы и таблицы:

- У `PUBLIC` отозваны все права на схемы `access` и `environments` и право `EXECUTE` на каждую функцию.
- Каждая роль получает `USAGE` на схему, если ей доступна хотя бы одна функция этой схемы. Ролям чатов схема `environments` недоступна.
- Прав на таблицы, последовательности и представления обеих схем нет ни у одной роли, кроме `registry_owner`.
- Права выдаются в том подэтапе, где создаётся функция. `QA-1.2` создаёт все роли, функции приложений, админки и реестра сред и выдаёт права на них. Функции тестовых пользователей и права на них добавляет `QA-2.4`.
- Внутренние функции схемы `access` в таблицу не входят: определение вызывающего по `session_user`, видимость записи, вычисляемое состояние. Их вызывают только функции из таблицы. Они принадлежат `registry_owner`, объявлены с тем же `search_path`, но без `SECURITY DEFINER`. Право `EXECUTE` на них есть только у владельца.
- Первая миграция выполняет `ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC` для роли `registry_owner` без `IN SCHEMA`. Форма `IN SCHEMA` право `PUBLIC` не отзывает. Эта настройка действует на функции, которые роль `registry_owner` создаёт в любой схеме текущей базы, а не только в двух схемах реестра. Другие базы экземпляра её не получают. Явный `REVOKE ALL … FROM PUBLIC` после каждой функции остаётся.
- Роль без права `USAGE` на схему при вызове функции или чтении таблицы этой схемы получает тот же код `42501`, что и при отсутствии права на сам объект.

Проверка прав в `QA-1.2`:

1. Тесты реестра запускаются на отдельном экземпляре PostgreSQL 17, а не в соседней базе экземпляра стенда. Роли общие для всего экземпляра, и тесты изменили бы роли стенда.
2. В тестовом экземпляре все роли имеют `LOGIN` и тестовые пароли.
3. Для каждой роли открывается отдельное подключение. Проверка через `SET ROLE` не подходит: `session_user` остаётся прежним.
4. Для каждой пары «роль и функция» проверяется разрешение или отказ `42501` по таблице выше.
5. Для каждой роли, кроме `registry_owner`, проверяется отказ `42501` при чтении каждой таблицы обеих схем.

## Таблицы схемы `access`

### `access.accounts`

| Столбец | Тип | Ограничения |
|---|---|---|
| `id` | `uuid` | Первичный ключ, `DEFAULT gen_random_uuid()` |
| `login` | `text` | `NOT NULL`, `UNIQUE`, формат из раздела [«Логин»](#логин) |
| `display_name` | `text` | `NOT NULL`, длина от 1 до 64 |
| `kind` | `text` | `NOT NULL`, `participant` или `test` |
| `state` | `text` | `NOT NULL`, `DEFAULT 'active'`, `active`, `suspended` или `revoked` |
| `password_hash` | `text` | `NOT NULL`, шаблон из раздела [«Пароль и хеш»](#пароль-и-хеш) с якорями |
| `access_version` | `integer` | `NOT NULL`, `DEFAULT 1`, не меньше 1 |
| `suspension_seq` | `integer` | `NOT NULL`, `DEFAULT 0`, не меньше 0 |
| `environment` | `text` | `stage` или `prod`, только у тестовой записи |
| `expires_at` | `timestamptz` | Только у тестовой записи |
| `messages_allowed` | `integer` | `0` или `1`, только у тестовой записи |
| `created_at` | `timestamptz` | `NOT NULL`, `DEFAULT now()` |
| `created_by` | `text` | `NOT NULL`, `admin` или `qa_runner` |

Ограничения `CHECK` на строку:

- У записи `participant` столбцы `environment`, `expires_at`, `messages_allowed` равны `NULL`, `created_by` равно `admin`, логин не начинается с `test-`.
- У записи `test` эти три столбца заполнены, `created_by` равно `qa_runner`, логин начинается с `test-`, состояние не равно `suspended`.

Строки не удаляются. Удаление не нужно ни одной функции, логин остаётся занятым навсегда.

### `access.applications`

| Столбец | Тип | Ограничения |
|---|---|---|
| `role_name` | `text` | Первичный ключ |
| `app` | `text` | `NOT NULL`, `chat`, `factory`, `qa`, `qa_runner` или `admin` |
| `environment` | `text` | `stage` или `prod`. Заполнено только у `app = 'chat'` |

### `access.events`

| Столбец | Тип | Ограничения |
|---|---|---|
| `id` | `bigint` | Первичный ключ, `GENERATED ALWAYS AS IDENTITY` |
| `at` | `timestamptz` | `NOT NULL`, `DEFAULT now()` |
| `app` | `text` | `NOT NULL`, перечисление «Приложение» |
| `environment` | `text` | `stage`, `prod` или `NULL` |
| `event` | `text` | `NOT NULL`, перечисление «Событие» |
| `account_id` | `uuid` | Ссылка на `access.accounts(id)` или `NULL` |
| `result` | `text` | `NOT NULL`, `ok` или `denied` |
| `reason` | `text` | Перечисление «Причина» или `NULL` |

Допустимые сочетания закреплены ограничениями `CHECK` по таблице из раздела [«Журнал и перечисления»](#журнал-и-перечисления).

### `access.sessions`

Общие сеансы панелей Factory и QA Studio. Сеансы чатов здесь не хранятся.

| Столбец | Тип | Ограничения |
|---|---|---|
| `token_hash` | `bytea` | Первичный ключ, SHA-256 токена из cookie, 32 байта |
| `account_id` | `uuid` | `NOT NULL`, ссылка на `access.accounts(id)` |
| `access_version` | `integer` | `NOT NULL`, версия доступа при входе |
| `expires_at` | `timestamptz` | `NOT NULL`, `DEFAULT now() + interval '7 days'` |

### `access.login_attempts`

Выполняющиеся и неудачные попытки входа в панели Factory и QA Studio за 15 минут.

| Столбец | Тип | Ограничения |
|---|---|---|
| `id` | `uuid` | Первичный ключ, `DEFAULT gen_random_uuid()` |
| `source_hash` | `bytea` | `NOT NULL`, ключ источника, 32 байта |
| `pair_hash` | `bytea` | Ключ пары, 32 байта. `NULL`, если после неудачи был успешный вход |
| `pending` | `boolean` | `NOT NULL`, `DEFAULT true`. `false` у неудачной попытки |
| `at` | `timestamptz` | `NOT NULL`, время начала попытки или время неудачи |

### `access.settings`

| Столбец | Тип | Ограничения |
|---|---|---|
| `id` | `boolean` | Первичный ключ, `DEFAULT true`, `CHECK (id)`. Строка одна |
| `paid_allowed` | `boolean` | `NOT NULL`, `DEFAULT true` |
| `paid_changed_at` | `timestamptz` | `NOT NULL`, `DEFAULT now()` |

Миграция `QA-1.2` вставляет единственную строку.

### `access.migrations`

| Столбец | Тип | Ограничения |
|---|---|---|
| `name` | `text` | Первичный ключ, имя файла миграции без `.sql` |
| `applied_at` | `timestamptz` | `NOT NULL`, `DEFAULT now()` |

Таблицу создаёт `access/migrations/migrate.sql` через `CREATE TABLE IF NOT EXISTS` и пишет в неё строку после каждой применённой миграции. Пишет только команда подготовки под ролью `registry_owner`. Прав на таблицу, как и на остальные таблицы схемы, нет ни у одной роли, кроме владельца.

## Функции приложений

Общие правила:

- Неверные аргументы дают исключение `22023`: `NULL` там, где значение обязательно, значение вне перечисления или вне границ.
- Отказ по роли даёт `42501`.
- Время возвращается как `timestamptz`. В ответах API оно записывается в UTC.
- Поле `state` в ответах функций вычисляется: `expired` для тестовой записи с истёкшим сроком, если она не отозвана. Срок сравнивается с часами базы, `now()`.

### `access.login_lookup`

```sql
access.login_lookup(p_login text)
RETURNS TABLE (account_id uuid, password_hash text, access_version integer)
```

- Возвращает ноль или одну строку.
- Строка возвращается для видимой записи в любом состоянии, включая `revoked` и `expired`. Состояние проверяет `access.login_finish`.
- Пустая строка даёт ноль строк. `NULL` даёт `22023`.

### `access.login_finish`

```sql
access.login_finish(p_account_id uuid, p_access_version integer, p_password_ok boolean)
RETURNS TABLE (
  account_id uuid,
  state text,
  access_version integer,
  suspension_seq integer,
  is_test boolean,
  environment text,
  expires_at timestamptz,
  messages_allowed integer,
  display_name text
)
```

Функция принимает окончательное решение о входе и пишет событие. Проверка и запись события выполняются в одной транзакции под блокировкой строки записи `FOR UPDATE`. При успехе возвращается одна строка: поля статуса и `display_name`, `state` равно `active`. При отказе возвращается ноль строк.

`p_account_id` и `p_access_version` могут быть `NULL`, если `access.login_lookup` не вернула строку. `p_password_ok` равный `NULL` даёт `22023` без события. `p_access_version` равный `NULL` при существующей видимой записи даёт отказ `changed`, если раньше не сработала другая строка таблицы.

| Условие, проверяется сверху вниз | Событие | `account_id` | Причина |
|---|---|---|---|
| `p_account_id` равен `NULL`, запись не существует или не видна роли | `login_denied` | `NULL` | `unknown_login` |
| `p_password_ok` равен `false` | `login_denied` | идентификатор | `wrong_password` |
| Состояние `suspended` | `login_denied` | идентификатор | `suspended` |
| Состояние `revoked` | `login_denied` | идентификатор | `revoked` |
| Тестовая запись, срок истёк | `login_denied` | идентификатор | `expired` |
| `access_version` записи не равна `p_access_version` или `p_access_version` равен `NULL` | `login_denied` | идентификатор | `changed` |
| Иначе | `login` | идентификатор | нет |

- Фактическое состояние записи имеет приоритет перед изменением версии.
- Причина `changed` означает, что версия записи не равна переданной или версия не передана для видимой записи. При правильном порядке вызовов это значит, что запись изменилась после `access.login_lookup`: выполнена `reset` либо `suspend` и `resume`. Проверенный хеш мог устареть, поэтому вход отклоняется. Участник повторяет вход.
- Событие `login` подтверждает, что реестр разрешил вход: пароль верен, запись открыта. Создание сеанса оно не подтверждает. Если после него сеанс или профиль не сохранился, клиент получает `503`, а событие остаётся.
- Приложение вызывает функцию отдельной транзакцией и фиксирует её до создания профиля и сеанса. Поэтому событие `login_denied` сохраняется при ответе `401`, а откат транзакции приложения событие не удаляет.

### `access.record_logout`

```sql
access.record_logout(p_account_id uuid)
RETURNS void
```

Пишет событие `logout` для видимой записи в любом состоянии. Для невидимой или несуществующей записи ничего не пишет и ошибки не даёт. `p_account_id` равный `NULL` даёт `22023`.

### `access.account_status`

```sql
access.account_status(p_account_id uuid)
RETURNS TABLE (
  account_id uuid,
  state text,
  access_version integer,
  suspension_seq integer,
  is_test boolean,
  environment text,
  expires_at timestamptz,
  messages_allowed integer
)
```

- Возвращает ноль или одну строку для видимой записи. `p_account_id` равный `NULL` даёт `22023`.
- `state` принимает значения `active`, `suspended`, `revoked`, `expired`.
- `environment`, `expires_at`, `messages_allowed` заполнены только у тестовой записи.
- В статусе нет логина, имени и хеша. Исполнитель QA получает только статус и свои тестовые записи. Функции поиска и завершения входа ему недоступны, поэтому хеш участника он получить не может.

### `access.session_open`

```sql
access.session_open(p_token_hash bytea, p_account_id uuid, p_access_version integer, p_previous_hash bytea)
RETURNS timestamptz
```

- Создаёт сеанс панелей и возвращает его срок.
- Возвращает `NULL` и ничего не меняет, если запись не видна роли, не находится в состоянии `active` или её `access_version` не равна `p_access_version`. Приложение отвечает `401 invalid_credentials`.
- При успехе удаляет сеанс `p_previous_hash` и истёкшие сеансы этого участника. `p_previous_hash` может быть `NULL`.

### `access.session_status`

```sql
access.session_status(p_token_hash bytea)
RETURNS TABLE (
  account_id uuid,
  display_name text,
  expires_at timestamptz,
  session_version integer,
  state text,
  access_version integer,
  suspension_seq integer,
  is_test boolean
)
```

- Возвращает сеанс вместе со свежим статусом записи одной строкой. Если сеанса нет или его срок истёк, строк нет.
- `expires_at` содержит срок сеанса, `session_version` версию доступа при входе.
- Решение принимает приложение: сеанс действует, если `state = 'active'`, `is_test = false` и `session_version` равна `access_version`.

### `access.session_close`

```sql
access.session_close(p_token_hash bytea)
RETURNS uuid
```

Удаляет сеанс и возвращает `account_id` его участника. Если сеанса не было, возвращает `NULL`.

### `access.login_begin`

```sql
access.login_begin(p_source_hash bytea, p_pair_hash bytea)
RETURNS TABLE (attempt_id uuid, retry_after integer)
```

- Проверяет пределы из раздела [«Ограничение частоты»](#ограничение-частоты) и занимает место для попытки. Обращения с одним источником выполняются по очереди.
- Если попытка допущена, возвращает `attempt_id`. Иначе `attempt_id` равен `NULL`, а `retry_after` содержит число секунд для заголовка `Retry-After`.

### `access.login_end`

```sql
access.login_end(p_attempt_id uuid, p_outcome text)
RETURNS void
```

Записывает исход попытки:

- `ok`: освобождает место и обнуляет неудачи пары. Неудачи источника остаются;
- `denied`: превращает попытку в неудачу с текущим временем;
- `released`: освобождает место, неудача не засчитывается.

### `access.paid_operations_allowed`

```sql
access.paid_operations_allowed()
RETURNS boolean
```

Возвращает `access.settings.paid_allowed`.

### `access.create_test_user`

```sql
access.create_test_user(p_environment text, p_messages_allowed integer, p_password_hash text)
RETURNS TABLE (account_id uuid, login text, expires_at timestamptz)
```

- Доступна только `qa_runner`, создаётся в `QA-2.4`.
- Параметры задают только среду (`stage` или `prod`), число разрешённых сообщений (`0` или `1`) и хеш. Значение вне этих множеств или хеш, который не совпадает с шаблоном, дают `22023`.
- Остальное функция задаёт сама: `kind = 'test'`, `state = 'active'`, `expires_at = now() + interval '30 minutes'`, `created_by = 'qa_runner'`, `display_name` равно логину.
- Логин: `'test-' || left(replace(gen_random_uuid()::text, '-', ''), 16)`. Расширения для этого не нужны. Совпадение с занятым логином даёт ошибку уникальности `23505`. Исполнитель повторяет вызов с тем же хешем.
- Пишет событие `create`: приложение `qa_runner`, среда записи.
- Пароль создаёт исполнитель тем же генератором, что и админка. Логин и пароль исполнитель передаёт доверенной фикстуре через стандартный ввод.

### `access.revoke_test_user`

```sql
access.revoke_test_user(p_account_id uuid)
RETURNS boolean
```

- Доступна только `qa_runner`, создаётся в `QA-2.4`.
- Меняет только запись с `kind = 'test'` в состоянии `active`, в том числе с истёкшим сроком. Состояние становится `revoked`, `access_version` и `suspension_seq` увеличиваются на 1, пишется событие `revoke` с приложением `qa_runner` и средой записи. Возвращает `true`.
- Для отозванной тестовой записи, записи участника и неизвестного идентификатора возвращает `false` без изменений и без события.
- Исполнитель один, он отзывает тестовые записи обеих сред.

## Функции админки

Функции доступны только `registry_admin`. Изменение записи, счётчиков и запись в журнал выполняются в одной транзакции под блокировкой строки `FOR UPDATE`. Одновременные команды поэтому выполняются по очереди. Аргументы проверяются до записи. Неверный аргумент даёт `22023`.

| Функция | Команда | Результат |
|---|---|---|
| `access.admin_create(p_login text, p_display_name text, p_password_hash text)` | `create` | `uuid` новой записи. Занятый логин даёт `23505` |
| `access.admin_reset(p_login text, p_password_hash text)` | `reset` | `text`: `ok`, `not_found`, `invalid_state` |
| `access.admin_set_state(p_login text, p_action text)` | `suspend`, `resume`, `revoke` | `text`: `ok`, `not_found`, `invalid_state` |
| `access.admin_list()` | `list` | Таблица участников, столбцы ниже |
| `access.admin_log(p_login text, p_include_tests boolean, p_limit integer)` | `log` | Строки журнала, столбцы ниже |
| `access.admin_set_paid(p_allowed boolean)` | `paid` | `boolean`: `true`, если значение изменилось |

- `access.admin_create` создаёт запись участника. Логин не по формату или с префиксом `test-`, `display_name` вне границ и хеш не по шаблону дают `22023`. `p_display_name` равный `NULL` заменяется логином. Пишется событие `create`.
- `access.admin_reset` и `access.admin_set_state` работают только с записями участников. Логин тестовой записи и неизвестный логин дают `not_found`. Логин в этих функциях и в `access.admin_log` служит только ключом поиска и по формату не проверяется: строка любого вида ищется как есть. `p_login` равный `NULL` в `access.admin_reset` и `access.admin_set_state` даёт `22023`. Недопустимый переход даёт `invalid_state`. Отказ в журнал не пишется. Успех пишет событие с именем команды. `p_action` вне `suspend`, `resume`, `revoke` даёт `22023`.
- `access.admin_set_paid` пишет `paid_stop` или `paid_allow` и меняет `paid_changed_at`. Если значение не изменилось, события нет.
- Хешей функции админки не возвращают. Прямой доступ к столбцу `password_hash` есть только у `registry_owner`. Роли `chat_stage`, `chat_prod`, `factory` и `qa_api` получают хеш одной видимой записи по логину через `access.login_lookup`. Роли `registry_admin` и `qa_runner` хешей не получают. Список хешей не может получить ни одна роль, кроме `registry_owner`.

`access.admin_list()` возвращает участников, упорядоченных по `login`:

| Столбец | Тип | Значение |
|---|---|---|
| `login` | `text` | Логин |
| `display_name` | `text` | Имя |
| `state` | `text` | `active`, `suspended`, `revoked` |
| `created_at` | `timestamptz` | Дата создания |
| `last_login_chat_stage` | `timestamptz` | Последнее событие `login` приложения `chat` среды `stage` |
| `last_login_chat_prod` | `timestamptz` | То же для среды `prod` |
| `last_login_factory` | `timestamptz` | Последнее событие `login` приложения `factory` |
| `last_login_qa` | `timestamptz` | Последнее событие `login` приложения `qa` |

«Последний вход» равен времени последнего события `login`, то есть последнего разрешённого входа. Если события нет, значение `NULL`.

`access.admin_log(p_login, p_include_tests, p_limit)` возвращает строки журнала по убыванию `id`:

| Столбец | Тип |
|---|---|
| `id` | `bigint` |
| `at` | `timestamptz` |
| `app` | `text` |
| `environment` | `text` |
| `event` | `text` |
| `login` | `text`, `NULL` для события без записи |
| `result` | `text` |
| `reason` | `text` |

- `p_login` равный `NULL` выбирает весь журнал. Иначе выбираются события записи с этим логином. Неизвестный логин даёт ноль строк.
- `p_include_tests` равный `false` исключает события тестовых записей.
- `p_limit` от 1 до 1000. Команда `log` по умолчанию передаёт 100.
- `p_include_tests` или `p_limit` равный `NULL` и `p_limit` вне границ дают `22023`.

### Переходы и счётчики

| Команда | Из состояния | В состояние | `access_version` | `suspension_seq` |
|---|---|---|---|---|
| `create` | нет записи | `active` | 1 | 0 |
| `reset` | `active`, `suspended` | то же | +1 | без изменений |
| `suspend` | `active` | `suspended` | +1 | +1 |
| `resume` | `suspended` | `active` | без изменений | без изменений |
| `revoke` | `active`, `suspended` | `revoked` | +1 | +1 |
| `revoke_test_user` | `active`, срок может истечь | `revoked` | +1 | +1 |

Для `access.admin_reset` и `access.admin_set_state` остальные сочетания дают `invalid_state`. `access.revoke_test_user` в остальных случаях возвращает `false` без изменения записи и без события. Одновременные команды выполняются по очереди. После быстрых `suspend` и `resume` приложение может сразу увидеть `active` с новыми числами. Сеанс со старой `access_version` при этом получает `401`, работа со старым `suspension_seq` отменяется. Пример приведён в разделе [«Приостановка»](#приостановка).

## Журнал и перечисления

| Перечисление | Значения |
|---|---|
| Приложение | `chat`, `factory`, `qa`, `qa_runner`, `admin` |
| Среда | `stage`, `prod` |
| Вид записи | `participant`, `test` |
| Состояние записи | `active`, `suspended`, `revoked`. В ответах функций ещё `expired` |
| Событие | `login`, `login_denied`, `logout`, `create`, `reset`, `suspend`, `resume`, `revoke`, `paid_stop`, `paid_allow` |
| Результат | `ok`, `denied` |
| Причина | `unknown_login`, `wrong_password`, `suspended`, `revoked`, `expired`, `changed` |

Поля журнала: `id`, `at`, `app`, `environment`, `event`, `account_id`, `result`, `reason`. Допустимые сочетания:

| Событие | Приложение | `environment` | `account_id` | Результат и причина |
|---|---|---|---|---|
| `login`, `logout` | `chat`, `factory`, `qa` | Среда чата, у остальных `NULL` | Обязателен | `ok`, без причины |
| `login_denied` | `chat`, `factory`, `qa` | Среда чата, у остальных `NULL` | `NULL` тогда и только тогда, когда причина `unknown_login` | `denied`, причина обязательна |
| `create`, `reset`, `suspend`, `resume`, `revoke` участника | `admin` | `NULL` | Обязателен | `ok`, без причины |
| `create`, `revoke` тестовой записи | `qa_runner` | Среда тестовой записи | Обязателен | `ok`, без причины |
| `paid_stop`, `paid_allow` | `admin` | `NULL` | `NULL` | `ok`, без причины |

Журнал не хранит пароли, хеши, cookie, токены сеанса и CSRF, IP-адреса и их хеши, `User-Agent`, введённый неизвестный логин, тексты запросов. Попытки, отклонённые ограничением частоты, и отказы `401` защищённых запросов в журнал не пишутся. Журнал удаляется вместе с базой после показа.

## Вход, сеанс и статус

### Порядок обработки входа

Порядок одинаков в чате, фабрике и QA Studio:

1. Проверка `Origin`.
2. Проверка тела запроса по разделу [«Пароль и хеш»](#пароль-и-хеш).
3. Нормализация логина. Допуск ограничением частоты по разделу [«Ограничение частоты»](#ограничение-частоты). При отказе `429 rate_limited` с заголовком `Retry-After`, функции `access.login_lookup` и `access.login_finish` и вычисление `scrypt` не выполняются.
4. `access.login_lookup` с нормализованным логином или с пустой строкой.
5. Ровно одно вычисление `scrypt`: с хешем записи или с фиктивным хешем, если строки нет. Фиктивный хеш процесс создаёт при запуске из случайного пароля и случайной соли.
6. `access.login_finish`. Функция вызывается всегда: без строки с `NULL`, `NULL`, `false`, при несовпадении пароля с `false`.
7. Если функция вернула строку, приложение создаёт или обновляет профиль по `account_id` через `INSERT … ON CONFLICT (account_id)`, и новый сеанс с `access_version` из этой строки. Фабрика и QA Studio создают сеанс функцией `access.session_open`. Чат создаёт сеанс в своей схеме и заменяет сохранённый статус этой строкой. Если строки нет, ответ `401`.

Окончательное решение о входе принимает `access.login_finish` после вычисления хеша. Если `reset`, `suspend` или `revoke` завершились между шагами 4 и 6, вход отклоняется. Если команда завершилась после шага 6, сеанс хранит прежнюю `access_version` и перестаёт действовать по правилам проверки статуса.

### Одинаковый ответ

Неверный логин, логин неверного формата, неверный пароль, закрытая запись, истёкшая тестовая запись и тестовая запись чужой среды дают одинаковый ответ:

- `401`, код `invalid_credentials`, сообщение «Неверный логин или пароль.», `retryable: false`;
- одинаковые заголовки, без `Set-Cookie`;
- один вызов `access.login_lookup`, одно вычисление `scrypt` и один вызов `access.login_finish`.

Время ответа поэтому определяется вычислением `scrypt` и не зависит от причины отказа.

### Профиль и сеанс

- В каждом хранилище профилей (`chat_stage`, `chat_prod`, `qa`, SQLite фабрики) у профиля есть столбец `account_id` с ограничением `UNIQUE`. Одному `account_id` соответствует ровно один профиль. Два одновременных первых входа дают один профиль и два сеанса.
- Идентификатор профиля остаётся своим: `user_id` в чате, `prt_…` в фабрике. Он не равен `account_id`.
- Фабрика и QA Studio копируют `display_name` записи в профиль при входе. Если участник вошёл в другой панели, профиль создаётся или обновляется при первом защищённом запросе. Фабрика назначает профилю роль `admin`.
- Сеанс фабрики и QA Studio общий, он хранится в `access.sessions`. Вход в одной панели действует в другой. Выход в любой панели удаляет сеанс для обеих.
- Повторный вход создаёт новый независимый сеанс того же профиля. Если запрос входа пришёл с cookie действующего сеанса, прежний сеанс удаляется.
- Сеанс чата и общий сеанс панелей действуют 7 дней. Сеанс тестового пользователя действует до `min(now + 7 дней, expires_at записи)`.
- Сеанс хранит `account_id` и `access_version` из строки `access.login_finish`.
- Профили и сеансы, созданные по кодам, не переносятся и перестают действовать.

Cookie:

| Приложение | Имя на HTTPS | Имя без `Secure` при локальной работе |
|---|---|---|
| Чат | `__Host-vc_session` | `vc_session` |
| Фабрика и QA Studio, одна cookie | `__Host-vibe_session` | `vibe_session` |

Атрибуты: `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`, без `Domain`. Префикс `__Host-` требует `Secure`, поэтому без `Secure` имя остаётся без префикса.

### Проверка сеанса и статуса

Это две отдельные проверки, выполняются обе. Фабрика и QA Studio получают сеанс и статус одним вызовом `access.session_status` и не хранят ни то, ни другое. Правила о сохранённом статусе ниже относятся только к чату.

Сеанс:

- Чат ищет сеанс в своей базе, фабрика и QA Studio в реестре. Проверяется и срок сеанса.
- Проверка выполняется при каждом защищённом запросе, при каждой периодической проверке SSE и перед отправкой накопленных событий. Сохранённого значения для неё нет.
- После выхода, замены сеанса новым входом с той же cookie и истечения срока запрос сразу получает `401 unauthorized`, а поток закрывается при ближайшей проверке, хотя `access_version` не менялась.

Статус записи в реестре:

- Сохранённый статус хранится в памяти процесса чата по `account_id` не дольше 5 секунд. Срок отсчитывается от момента отправки запроса в реестр, а не от получения ответа.
- У обращения к реестру общий предел 2 секунды. Он включает ожидание подключения из пула и выполнение запроса. Превышение предела считается недоступностью реестра.
- Защищённый запрос чата принимается по сохранённому статусу, если ему меньше 5 секунд, `state = 'active'` и `access_version` равна версии сеанса.
- В остальных случаях приложение вызывает `access.account_status` и решает по свежему статусу. Отказ по сохранённому статусу не выдаётся никогда. Иначе после `resume` или `reset` новый сеанс отклонялся бы до 5 секунд.
- По свежему статусу запрос отклоняется с `401 unauthorized`, если строки нет, `state` не равно `active` или `access_version` не равна версии сеанса. Сеанс при этом не удаляется.
- Номер `suspension_seq` из статуса сохраняется вместе с работой, которую создаёт запрос.

Потоки SSE:

1. Перед началом потока и при повторном подключении проверяются сеанс и статус по правилам защищённого запроса. Если реестр недоступен, ответ `503 access_unavailable`. Чат допускает годный сохранённый статус.
2. Затем не реже раза в 5 секунд по таймеру поток проверяет сеанс и получает свежий статус. Сохранённый статус для этой проверки не используется. Таймер не зависит от потока событий.
3. Периодическая проверка целиком ограничена 2 секундами: ожидание подключения, чтение сеанса и получение свежего статуса. Превышение предела закрывает поток.
4. Перед отправкой накопленных событий проверяются сеанс и статус. Чату достаточно статуса, сохранённого меньше 5 секунд назад.
5. При отказе любой проверки, недоступности реестра или базы приложения и превышении предела поток закрывается без следующих событий.

Незавершённая работа: процесс, который её ведёт, раз в 5 секунд получает свежий статус её участника. Работа отменяется, если строки нет, `state` не равно `active` или `suspension_seq` отличается от сохранённого. Порядок отмены в чате, фабрике и QA Studio описан в [описании доступа](../../docs/qa-studio/ACCESS.md#незавершённая-работа).

Сроки:

- Фабрика и QA Studio отклоняют первый же защищённый запрос после изменения записи. Чат перестаёт принимать запросы не позже чем через 5 секунд.
- Поток закрывается и работа отменяется не позже чем через 5 + 2 = 7 секунд.
- Запас до 10 секунд из описания доступа оставлен на планирование задач процесса.

## Ограничение частоты

Фабрика и QA Studio считают попытки вместе, в таблице реестра `access.login_attempts`. Смена панели не даёт дополнительных попыток. Обе панели вычисляют одинаковые ключи:

- источник: SHA-256 от адреса источника;
- пара: SHA-256 от строки «адрес источника, перевод строки, нормализованный логин».

Хеш адреса не скрывает адрес от того, кто может прочитать таблицу: адреса легко перебрать. Поэтому права на таблицу есть только у `registry_owner`, а строки старше 15 минут удаляются при следующей попытке входа. В журнал ключи не попадают.

Чат хранит свои счётчики в памяти процесса (`SessionRateLimiter`). Их ключ: HMAC-SHA256 на секрете процесса от нормализованного логина и адреса источника.

| Счётчик | Ключ | Предел за 15 минут |
|---|---|---|
| Пара | Нормализованный логин и адрес источника | 5 |
| Источник | Адрес источника | 30 |

Нормализованный логин здесь равен `login.strip().lower()`, в том числе если он не подходит под формат.

Допуск и учёт:

1. Допуск и учёт выполняются под одной блокировкой.
2. Попытка допускается, если в каждом счётчике сумма неудач за окно и выполняющихся попыток меньше предела. Иначе ответ `429 rate_limited`.
3. Допущенная попытка занимает место в обоих счётчиках.
4. Исход освобождает или закрепляет место. Успешный вход освобождает оба места и обнуляет неудачи пары. Ответ `503` освобождает оба места. Ответ `401 invalid_credentials` превращает оба места в неудачи с текущим временем.

- Одновременные запросы поэтому не превышают предел.
- Ответы `429` в счётчики не попадают.
- Счётчик ведётся одинаково для существующего и неизвестного логина.
- `Retry-After` равен числу секунд до выхода из окна самой старой неудачи в счётчике, который отказал, не меньше 1. Если в этом счётчике нет неудач, а предел заняли выполняющиеся попытки, `Retry-After` равен 1.
- Перезапуск фабрики или QA Studio общие счётчики не меняет. Перезапуск чата обнуляет его счётчики. Это принятое ограничение.
- Если панель не смогла записать исход попытки, место остаётся занятым 15 минут с начала попытки. Так происходит при остановке процесса или недоступности реестра во время входа.

Счётчика по одному логину без источника нет. Это отступление от совета OWASP. Причина: пароль случайный, 93 бита, перебор с многих адресов невозможен. Блокировка записи по логину позволила бы постороннему закрыть вход участнику.

Адрес источника:

- Без доверенного прокси источником служит адрес соединения.
- За доверенным прокси источником служит элемент `X-Forwarded-For` с номером `N` от конца, где `N` равно числу доверенных прокси. Для Caddy на стенде и на сервере `N = 1`. Значение, которое подставил клиент, оказывается левее и не используется.
- Чат уже работает так: настройки `TRUST_PROXY_HEADERS`, `PROXY_HOPS`, `CLIENT_IP_SOURCE`.
- За Caddy адресом соединения служит адрес прокси, и 30 неудач одного участника закрыли бы вход всем. Поэтому фабрика с `QA-5.3` и QA Studio с `QA-2.2` используют такие же настройки доверенного прокси, как у чата.
- Приёмка `QA-5.9` и `QA-2.9` повторяет проверку из `QA-0.7`: два адреса клиента учитываются отдельно, подставленный заголовок не помогает.

Запуски QA:

- Контейнеры попыток QA приходят с одного адреса. Успешные входы тестовых пользователей после завершения места не занимают.
- Постоянный набор тестов не должен содержать неудачных входов.
- Серия неверных паролей проверяется отдельным тестом с одним логином. Шестая попытка получает `429`, счётчик источника при этом содержит 5 неудач из 30.

## Недоступность и ошибки

При недоступности ответ один: `503`, код `access_unavailable`, `retryable: true`, сообщение «Проверка доступа временно недоступна. Повторите позже.». Тело в формате `ApiError` приложения.

| Что отказало | Вход | Защищённый запрос | Выход |
|---|---|---|---|
| Функция реестра: ошибка подключения, превышение предела 2 секунды, ошибка прав | `503`. Попытка неудачной не считается. Место в счётчиках панелей остаётся занятым, если не удалось записать и исход попытки | `503`. Чат принимает запрос, если есть годный сохранённый статус. Сеанс не удаляется | `503`, сеанс и cookie остаются. Чат выполняет выход, если есть годный сохранённый статус |
| Ожидание свободного места для `scrypt` дольше 5 секунд | `503` | нет | нет |
| База чата при чтении, записи или удалении сеанса | `503` | `503` | `503`, сеанс не удалён |
| База профилей. У QA Studio это общая PostgreSQL, у фабрики SQLite | `503` | `503` | Не используется |
| Только запись события `logout` | нет | нет | Сеанс удалён, ответ успешный, событие потеряно |

Выход:

- Выход чата требует действующий сеанс и CSRF-токен, как сейчас. Статус проверяется по правилам защищённого запроса. Успех подтверждается только после удаления сеанса. Затем вызывается `access.record_logout`.
- Выход в фабрике и QA Studio идемпотентен. Ответ `204` и удаление cookie выдаются, если сеанс удалён, если сеанса не было и если не удалась только запись события. Статус для выхода не запрашивается.
- Если удалить сеанс в фабрике или QA Studio не удалось, ответ `503 access_unavailable`. Повторный запрос после восстановления даёт `204`.
- Событие `logout` пишется, только если сеанс существовал.

SSE:

- До начала потока и при повторном подключении: `503 access_unavailable`, если недоступны база приложения или реестр. В чате с годным сохранённым статусом и доступной базой поток открывается и закрывается при первой периодической проверке, если реестр к ней не восстановился.
- Во время потока: поток закрывается без следующих событий. Повторное подключение подчиняется тому же правилу и после восстановления продолжает с `Last-Event-ID`.

Незавершённая работа: новая попытка платного обращения не начинается, пока не получены свежий статус и признак платных операций. Работа из-за недоступности реестра не отменяется.

### Будущие коды ошибок

Чат. Код `invalid_demo_code` удаляется, добавляются три кода:

| Код | HTTP | `retryable` | Сообщение | Когда |
|---|---|---|---|---|
| `invalid_credentials` | 401 | `false` | «Неверный логин или пароль.» | Вход отклонён по любой причине из раздела [«Одинаковый ответ»](#одинаковый-ответ) |
| `access_unavailable` | 503 | `true` | «Проверка доступа временно недоступна. Повторите позже.» | Реестр, база сеансов или место для `scrypt` недоступны |
| `paid_operations_stopped` | 503 | `false` | «Новые платные операции остановлены владельцем.» | Запрос на новое задание при остановке платных операций. В событии `failed`: задание остановлено перед платной попыткой |

Сообщение `unauthorized` в чате меняется на «Сеанс не найден или истёк. Войдите по логину и паролю.». Сообщение `rate_limited` для входа: «Слишком много попыток входа. Повторите позже.».

Фабрика. Код `invalid_access_code` заменяется на `invalid_credentials`, `codes_unavailable` на `access_unavailable`, добавляется `paid_operations_stopped`. HTTP, `retryable` и сообщения те же, что у чата. Сообщение `unauthorized` в фабрике: «Сеанс не найден или истёк. Войдите по логину и паролю.». Сообщение `429` входа: «Слишком много попыток входа. Повторите позже.».

QA Studio использует те же коды, HTTP, `retryable` и сообщения.

## Будущие запросы и ответы приложений

Операции чата и фабрики перенесены в их действующие контракты. Тела ошибок записаны в действующем формате `ApiError`: поля `code`, `message`, `retryable`, `operation_id`. Идентификатор операции в чате имеет вид `op_` и 32 шестнадцатеричных символа, в фабрике `op_` и 8 символов.

Тело входа одинаково во всех приложениях:

| Поле | Тип | Ограничения |
|---|---|---|
| `login` | строка | От 1 до 64 символов |
| `password` | строка | От 1 до 128 символов |

Лишнее или отсутствующее поле даёт `422 validation_error`.

### Чат

Операции реализованы в `QA-1.4` и перенесены в действующий контракт чата: файл `apps/chat/contracts/api.md` в репозитории `vibe-chat-app`, раздел «Сеанс». Там описаны `POST /api/session` со схемой запроса `SessionRequest` и ответом `Session`, `GET /api/me` и `POST /api/logout` с ответом `LogoutResponse`, пустым объектом. Прежний маршрут `POST /api/demo-session` удалён.

### Фабрика

Операции реализованы в `QA-5.3` и перенесены в [действующий контракт фабрики](../../apps/factory/contracts/api.md#post-apifactory-session). Там описаны `POST /api/factory-session` со схемой запроса `FactorySessionRequest` и ответом `Participant`, `DELETE /api/factory-session`, `GET /api/me` и проверка сеанса и статуса в потоках `GET /api/tasks/{id}/events` и `GET /api/events`. Вход по кодам удалён.

### QA Studio

Операции входа и выхода описаны в [контракте QA Studio](../../apps/qa/contracts/api.md#сеанс). Применяются общие правила этого документа. Тестовую запись роль `qa_api` не видит.

QA Studio проверяет `Host` каждого запроса по списку разрешённых адресов. Для каждого изменяющего запроса, включая вход и выход, требуется точное совпадение `Origin` со схемой, хостом и портом панели. Отсутствующий `Origin`, значение `null`, соседний поддомен или неверный `Host` дают `403 forbidden_origin` до обработки запроса.

## Тестовые пользователи

- Исполнитель QA создаёт тестового пользователя функцией `access.create_test_user` и сохраняет идентификатор, среду и попытку в базе QA до передачи пароля фикстуре.
- Запись видна только чату своей среды и `qa_runner`. Вход в чат другой среды, в фабрику и в QA Studio даёт `401 invalid_credentials` с событием `login_denied` и причиной `unknown_login`.
- Срок записи 30 минут от создания. Сеанс чата не переживает срок записи. После срока `access.account_status` возвращает `state = 'expired'`, запросы получают `401 unauthorized`.
- После завершения попытки исполнитель вызывает `access.revoke_test_user`. После своего перезапуска он отзывает оставшиеся записи. Если идентификатор не успел сохраниться, запись истекает сама.
- Чат считает сообщения тестового пользователя при создании задания. При превышении `messages_allowed` или явном выборе `model = "image"` чат возвращает `429 quota_exceeded` до любого обращения к провайдеру. Задание не создаётся, квота сообщений не расходуется.
- При `model = "auto"` или выборе текстовой модели чат в пределах квоты принимает сообщение независимо от текста и возвращает `202`. Если классификатор вернул `intent = "image"`, задание завершается в состоянии `failed` с кодом `quota_exceeded`. Квота не возвращается. Чат никогда не вызывает генератор изображений для тестовой записи.

## Остановка платных операций

- Признак хранит `access.settings.paid_allowed`. Меняет его только `access.admin_set_paid`.
- Приложение вызывает `access.paid_operations_allowed()` перед каждой попыткой платного обращения, без сохранения ответа.
- Новый запрос на платную операцию при остановке получает `503 paid_operations_stopped`, `retryable: false`.
- Задание чата, которое уже выполняется, перед следующей платной попыткой завершается событием `failed` с кодом `paid_operations_stopped`. Это реализует `QA-1.5`.
- Если признак получить нельзя, попытка не начинается и ждёт восстановления реестра.

## Реестр сред

### `environments.versions`

| Столбец | Тип | Ограничения |
|---|---|---|
| `environment` | `text` | `NOT NULL`, `stage` или `prod` |
| `version_no` | `integer` | `NOT NULL`, от 1, растёт на 1 внутри среды. Первичный ключ `(environment, version_no)` |
| `url` | `text` | `NOT NULL`, источник вида `https://stage.test` без пути, `\Ahttps://[a-z0-9.-]+(:[0-9]{1,5})?\Z` |
| `commit_sha` | `text` | `NOT NULL`, `\A[0-9a-f]{40}\Z` |
| `base_sha` | `text` | `\A[0-9a-f]{40}\Z` или `NULL`. Не равен `commit_sha` |
| `change` | `text` | `NOT NULL`, `register`, `release` или `rollback` |
| `release_ref` | `text` | Идентификатор кандидата выпуска фабрики, `\Arel_[A-Za-z0-9]{1,60}\Z`, до 64 символов. `UNIQUE (environment, release_ref)` |
| `source` | `text` | `NOT NULL`, `admin` или `factory` |
| `registered_at` | `timestamptz` | `NOT NULL`, `DEFAULT now()` |

Ограничения `CHECK` на строку:

- `source = 'admin'`: `change = 'register'`, `release_ref` равен `NULL`.
- `source = 'factory'`: `change` равен `release` или `rollback`, `release_ref` заполнен. До миграции `0010_prod_factory` фабрика записывала только `stage`.

Текущая версия среды: строка с наибольшим `version_no`. История остаётся в таблице, функции чтения истории нет.

### Обращения к `stage`

Таблицей `environments.stage_requests` владеет `registry_owner`. Поля `request_no`, `kind`, `object_id`, `initiator`, `requested_at`, `state` и `lease_until` задают порядок, вид операции, объект, имя инициатора, время обращения, состояние и срок аренды. Доступ к таблице и последовательности есть только у владельца. Функции проверяют вызывающее приложение через `access.caller`.

1. `environments.take_stage(p_run text, p_initiator text)` создаёт обращение `run` в состоянии `waiting` или использует существующее. Под блокировкой `pg_advisory_xact_lock(hashtext('environments.stage'))` первое ожидающее обращение при свободной среде получает `held`. Функция возвращает `true` только при выдаче доступа. Повторный опрос сохраняет место в очереди. Уникальный индекс разрешает единственного держателя.
2. `environments.renew_stage(p_run text)` продлевает действующую аренду запуска на 15 секунд от текущего времени. Возвращает `false`, если обращение не удерживает доступ или срок истёк.
3. `environments.release_stage(p_run text)` снимает ожидание или переводит держателя в `released`. Истечение срока запрещает продление. Перед освобождением исполнитель удаляет оставшиеся контейнеры и отзывает пользователей. До очистки следующий запуск не получает доступ.
4. `environments.stage_queue()` возвращает ожидающих и держателя в порядке `request_no`, без поля `lease_until`. Читают роли `qa_api`, `qa_runner` и `factory`.

Постановка и выдача доступа для всех четырёх видов выполняются под одной блокировкой `environments.stage`. Блокировка держится до конца транзакции вызывающего. Поэтому обращение с меньшим номером становится видимым раньше, чем решается выдача следующему. Миграция `0007_stage_factory` переводит под эту блокировку и `request_research`. До неё одновременные постановка исследования и выдача доступа запуску могли нарушить порядок. Та же блокировка служит блокировкой среды в `environments.register` для `stage`, поэтому ручная регистрация и обращения фабрики выполняются по очереди. Изменять обращения `run` и `research` может только `qa_runner`. У `release` и `rollback` срок аренды всегда равен `NULL`. Перед освобождением фабрика устанавливает исход операции.

Миграция `0005_stage_research` добавляет функции вида `research`. Объект обращения: идентификатор задачи `tsk_…`. Исследование задачи повторяется после освобождения прежнего обращения, поэтому остальные функции принимают номер обращения. Так прежний исполнитель не продлит и не освободит новое обращение той же задачи. Право выполнения есть только у `qa_runner`.

1. `environments.request_research(p_task text, p_initiator text) RETURNS bigint` создаёт ожидающее обращение и возвращает его номер. Если у задачи уже есть неосвобождённое обращение `research`, функция завершается ошибкой `55006`. Неверные аргументы дают `22023`.
2. `environments.take_research(p_request bigint) RETURNS boolean` выдаёт доступ под той же блокировкой `environments.stage`, если обращение ожидает, стоит первым среди всех ожидающих видов и держателя нет. Аренда 15 секунд. Повторный вызов для удерживаемого обращения возвращает `false`, поэтому потерянная аренда повторно не выдаётся.
3. `environments.renew_research(p_request bigint) RETURNS boolean` продлевает только действующую аренду этого обращения.
4. `environments.release_research(p_request bigint) RETURNS boolean` переводит это обращение вида `research` в `released` из ожидания или удержания. Обращения других видов и номеров не меняются.

Истёкшая аренда исследования или запуска блокирует `stage` до очистки браузера исполнителем QA. Фабрика не может освободить такое обращение.

Миграция `0007_stage_factory` добавляет операции для роли `factory`. Правила регистрации `stage` проверяет внутренняя функция `environments.check_stage_registration()` в триггере `BEFORE INSERT` таблицы `environments.versions`. Права выполнения этой функции нет ни у одной роли приложения.

1. `environments.request_factory_stage(p_kind text, p_release text, p_initiator text) RETURNS bigint` возвращает номер обращения. Вид равен `release` или `rollback`, идентификатор кандидата имеет формат `release_ref`, имя инициатора содержит от 1 до 64 символов. Повтор с теми же данными сохраняет номер и место действующего обращения. Изменение параметров и неверные аргументы дают `22023`. После регистрации результата и освобождения доступа новое обращение этого кандидата отклоняется с `55006`.
2. `environments.take_factory_stage(p_request bigint) RETURNS boolean` переводит обращение в `held`, если оно ожидает, стоит первым среди всех ожидающих видов и держателя нет. Функция возвращает `true`, если это обращение удерживает доступ, в том числе при повторном вызове. Срока аренды у фабрики нет, поэтому повтор после потери ответа не должен оставить `stage` занятым без ведома фабрики. Ожидающее обращение, освобождённое обращение, чужой вид и неизвестный номер дают `false`. `NULL` даёт `22023`. Само наличие доступа не разрешает повторную отправку деплоя: перед ней фабрика сверяет кандидата и журнал операций.
3. `environments.release_factory_stage(p_request bigint) RETURNS boolean` снимает ожидание или освобождает удерживаемый доступ по номеру обращения. Повторное освобождение, чужой вид и неизвестный номер возвращают `false`. `NULL` даёт `22023`. Устаревший исполнитель с прежним номером не освобождает новое обращение того же кандидата. При неизвестном исходе внешней операции фабрика не освобождает обращение.

`request_factory_stage`, `take_factory_stage` и проверка регистрации `stage` требуют уровня изоляции `read committed`. При `repeatable read` и `serializable` снимок данных берётся до блокировки, и порядок можно нарушить. Такие вызовы завершаются ошибкой `25000` без изменений.

### Функции реестра сред

```sql
environments.current()
RETURNS TABLE (
  environment text,
  version_no integer,
  url text,
  commit_sha text,
  base_sha text,
  change text,
  release_ref text,
  source text,
  registered_at timestamptz
)
```

Возвращает по одной текущей строке на каждую зарегистрированную среду. Роли: `factory`, `qa_api`, `qa_runner`, `registry_admin`.

```sql
environments.register(
  p_environment text,
  p_url text,
  p_commit_sha text,
  p_base_sha text,
  p_change text,
  p_release_ref text
)
RETURNS integer
```

- Возвращает `version_no` новой или повторённой строки.
- Роли: `registry_admin` и `factory`. Вызывающий определяется по `access.applications`. Другая роль получает `42501`.
- Выбор базы, проверка повтора и вставка выполняются в одной транзакции под блокировкой среды `pg_advisory_xact_lock(hashtext('environments.' || p_environment))`. Одновременные вызовы админки и фабрики поэтому выполняются по очереди.
- Нарушение правил ниже даёт `22023`.

Правила `base_sha`:

| Среда и вызывающий | Правило |
|---|---|
| `stage` или `prod`, админка, первая регистрация | `p_base_sha` может быть `NULL`: база неизвестна, выполняется весь постоянный набор |
| `stage` или `prod`, админка, следующая регистрация | Явный `p_base_sha` используется как есть. Без него: если `commit_sha` тот же, что у текущей версии, база копируется из неё. Иначе базой становится `commit_sha` текущей версии, то есть предыдущая опубликованная версия |
| `stage` или `prod`, фабрика | `p_base_sha` должен быть `NULL`. База выбирается так же, как у админки без явной базы |

Явный `p_base_sha`, равный `p_commit_sha`, даёт `22023`.

Правила для фабрики:

- Фабрика записывает `stage` и `prod`, только `change` `release` или `rollback`. Адрес изменить не может. Первую версию среды регистрирует админка.
- `p_release_ref` обязателен. Для `stage` это идентификатор кандидата выпуска или отката фабрики, по нему QA Studio строит ссылку на запись фабрики. Для `prod` это идентификатор выпуска на `prod`. Он же служит ключом повтора.
- Доступ через очередь нужен только для `stage`. Запись `prod` очередь не проверяет.
- На `stage` фабрика регистрирует проверенную версию, пока кандидат с указанным `release_ref` удерживает доступ к `stage`. При автоматическом откате исходное обращение `release` сохраняется до проверки восстановленной версии. В реестр записывается только итоговый `rollback`. Неподтверждённая сборка выпуска не записывается: после регистрации `rollback` тот же `release_ref` с `release` даёт `22023`. Ручной откат имеет своего кандидата и своё обращение `rollback`. Обращение ручного отката позволяет зарегистрировать только `rollback`. При отсутствии соответствующего держателя новая регистрация возвращает `55006`.
- Для ручной регистрации через админку дождитесь завершения обращений фабрики. При `release` или `rollback` в состоянии `waiting` или `held` регистрация `stage` отклоняется с `55006`. Админка возвращает код 4. Регистрация `prod` остаётся доступной.

Порядок обработки вызова фабрики:

1. Проверка роли и аргументов без чтения таблицы: среда известна, `p_change` равен `release` или `rollback`, `p_release_ref` заполнен, `p_base_sha` равен `NULL`, формат `p_url` и `p_commit_sha`.
2. Блокировка среды.
3. Поиск строки с тем же `release_ref`. Если она есть, а `url`, `commit_sha` и `change` совпадают с аргументами, функция возвращает её `version_no` и ничего не вставляет. Текущая версия при этом не проверяется. Если строка есть, а данные другие, ответ `22023`.
4. Новая регистрация: текущая версия среды должна существовать, иначе `22023`. `p_url` должен совпасть с `url` текущей версии, иначе `22023`.
5. Выбор базы по таблице выше, для `stage` проверка доступа кандидата, затем вставка.

Повтор после потери ответа или перезапуска фабрики поэтому возвращает прежний номер, даже если после первого вызова владелец зарегистрировал другую версию. История и база не меняются.

У админки `p_release_ref` равен `NULL`, `p_change` равен `register`.

### Команда `env`

1. Проверяет формат SHA: 40 символов `0-9a-f`. Проверяет формат адреса по шаблону столбца `url`.
2. Проверяет, что `--base`, если он задан, не равен SHA.
3. Запрашивает `GET <url>/api/version` с проверкой TLS. Перенаправления не выполняются, ответ `3xx` считается неподтверждённой версией. Флаг `--ca-file` добавляет корневой сертификат к системным. Проверку сертификата отключить нельзя.
4. Сравнивает поле `commit` ответа с переданным SHA.
5. При расхождении, `commit: null`, недоступном адресе, ошибке TLS и ответе не `200` запись не создаётся. Иначе вызывает `environments.register`.

Команда `env` без аргументов вызывает `environments.current()` и показывает текущие версии. Ею владелец проверяет результат регистрации. Порядок работы и коды выхода описаны в [инструкции админки](../admin/README.md#команда-env).

Ожидаемый SHA запуска и правила результата `stale` берутся из [архитектуры](../../docs/qa-studio/ARCHITECTURE.md#проверяемая-версия).

## Внешняя база

При показе база работает в Supabase. Ограничениям из [описания инфраструктуры](../../docs/qa-studio/INFRASTRUCTURE.md#supabase) контракт не противоречит:

- приложения и админка подключаются через session pooler под собственными ролями, порт `5432`, обычной строкой подключения;
- имя пользователя через общий pooler записывается как `[ROLE].[PROJECT-REF]`;
- расширения не нужны, `gen_random_uuid()` встроена в PostgreSQL 17;
- Data API выключен, схемы `access` и `environments` в него не входят;
- функции `SECURITY DEFINER` имеют заданный `search_path`, право `EXECUTE` у `PUBLIC` отозвано.

Роль `postgres` в Supabase не суперпользователь. Команде подготовки под этой ролью нужны:

- `CREATEROLE` для создания ролей и `CREATE` на базу для создания схем;
- право `SET ROLE` на `registry_owner`, `chat_stage` и `chat_prod`, чтобы создать схемы с этими владельцами и выполнить миграции под `registry_owner`. Создатель роли получает право администрирования её членства и может выдать членство себе сам.

Локально подготовка работает под суперпользователем, поэтому на стенде это не проявляется.

## Примеры

Во всех примерах участник: логин `maria`, имя «Мария», `account_id` `3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61`, пароль `example-password-A1`. Профиль чата `stage`: `user_id` `7b0c2f3e-5d1a-4c8e-9f21-3a6d8e4b1c90`. Профиль фабрики: `prt_5a1c9e2b7d40`. Тестовая запись: логин `test-9d2e4b7a1c3f4a8e`, `account_id` `9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38`, среда `stage`. Время UTC, 20 декабря 2026 года.

Строки журнала показаны массивами JSON с полями из раздела [«Журнал и перечисления»](#журнал-и-перечисления).

### Вход

Админка создаёт участника:

```sql
SELECT access.admin_create('maria', 'Мария', '$scrypt$ln=14,r=8,p=5$ZXhhbXBsZS1zYWx0LTAwMQ$YH99yNuMw1f6T9EUhnSmkCRgEqReNAkbzI6umhWdZ1c');
-- 3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61
```

Чат `stage` получает `POST /api/session` с телом из раздела [«Чат»](#чат) и вызывает функции:

```sql
SELECT * FROM access.login_lookup('maria');
-- 3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61 | $scrypt$ln=14,r=8,p=5$ZXhh… | 1
SELECT * FROM access.login_finish('3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61', 1, true);
```

Строка `access.login_finish`:

```json
{
  "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61",
  "state": "active",
  "access_version": 1,
  "suspension_seq": 0,
  "is_test": false,
  "environment": null,
  "expires_at": null,
  "messages_allowed": null,
  "display_name": "Мария"
}
```

Чат создаёт профиль и сеанс с `access_version = 1` и отвечает `201` с объектом `Session` из раздела [«Чат»](#чат).

Неверный пароль в фабрике:

```sql
SELECT * FROM access.login_lookup('maria');
SELECT * FROM access.login_finish('3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61', 1, false);
-- 0 строк
```

Неизвестный логин `Ivan+1` в фабрике: нормализованная строка `ivan+1` не подходит под формат.

```sql
SELECT * FROM access.login_lookup('');
-- 0 строк
SELECT * FROM access.login_finish(NULL, NULL, false);
-- 0 строк
```

Оба отказа дают `401` с телом `invalid_credentials` из раздела [«Фабрика»](#фабрика). Журнал:

```json
[
  {"id": 1, "at": "2026-12-20T09:55:00Z", "app": "admin", "environment": null, "event": "create", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null},
  {"id": 2, "at": "2026-12-20T10:00:00Z", "app": "chat", "environment": "stage", "event": "login", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null},
  {"id": 3, "at": "2026-12-20T10:01:00Z", "app": "factory", "environment": null, "event": "login_denied", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "denied", "reason": "wrong_password"},
  {"id": 4, "at": "2026-12-20T10:01:30Z", "app": "factory", "environment": null, "event": "login_denied", "account_id": null, "result": "denied", "reason": "unknown_login"}
]
```

### Повторный вход

Участник входит в чат `stage` со второго устройства тем же логином и паролем. Функции вызываются так же, как в разделе [«Вход»](#вход). `INSERT … ON CONFLICT (account_id)` находит существующий профиль `7b0c2f3e-5d1a-4c8e-9f21-3a6d8e4b1c90`. Создаётся второй сеанс, первый продолжает действовать. Ответ `201`:

```json
{
  "user_id": "7b0c2f3e-5d1a-4c8e-9f21-3a6d8e4b1c90",
  "expires_at": "2026-12-27T10:05:00Z",
  "csrf_token": "c5a2d0f38e4b59f7b1d6e9f2a3b4c5d6"
}
```

Участник выходит на первом устройстве:

```http
POST /api/logout HTTP/1.1
Host: stage.test
Origin: https://stage.test
Cookie: __Host-vc_session=<токен первого устройства>
X-CSRF-Token: b4f1c9e27d3a48e6a0c5f8d1e2b3a4c5
```

Чат удаляет сеанс, отвечает `200` с телом `{}` и вызывает `access.record_logout('3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61')`. Прежняя cookie первого устройства сразу получает `401 unauthorized` на `GET /api/me`. Второе устройство продолжает работать. Журнал:

```json
[
  {"id": 5, "at": "2026-12-20T10:05:00Z", "app": "chat", "environment": "stage", "event": "login", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null},
  {"id": 6, "at": "2026-12-20T10:06:00Z", "app": "chat", "environment": "stage", "event": "logout", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null}
]
```

Если запрос входа пришёл с cookie действующего сеанса этого же приложения, прежний сеанс удаляется до создания нового.

### Приостановка

До команд запись имеет `state = 'active'`, `access_version = 1`, `suspension_seq = 0`. Сеанс второго устройства хранит `access_version = 1`. Задание чата создано с `suspension_seq = 0`.

Админка выполняет `suspend` и сразу `resume`:

```sql
SELECT access.admin_set_state('maria', 'suspend');
-- ok
SELECT access.admin_set_state('maria', 'resume');
-- ok
SELECT access.admin_set_state('maria', 'resume');
-- invalid_state
```

| Момент | `state` | `access_version` | `suspension_seq` |
|---|---|---|---|
| До команд | `active` | 1 | 0 |
| После `suspend` | `suspended` | 2 | 1 |
| После `resume` | `active` | 2 | 1 |

Что видит чат, если обе команды завершились между двумя проверками статуса:

- Свежий статус показывает `active` с новыми числами:

```json
{
  "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61",
  "state": "active",
  "access_version": 2,
  "suspension_seq": 1,
  "is_test": false,
  "environment": null,
  "expires_at": null,
  "messages_allowed": null
}
```

- Сохранённый статус с `access_version = 1` мог принять запрос не дольше 5 секунд после команд. Затем запрос с сеансом `access_version = 1` получает свежий статус и `401 unauthorized`.
- Поток SSE этого сеанса закрывается при ближайшей проверке по таймеру, не позже чем через 7 секунд.
- Задание с `suspension_seq = 0` отменяется: номер в реестре равен 1. Отменённое задание не возвращается.
- Для продолжения нужен новый вход. Новый сеанс получает `access_version = 2`.

Вход во время `suspended` даёт `401 invalid_credentials` с причиной `suspended` в журнале. Журнал:

```json
[
  {"id": 7, "at": "2026-12-20T10:10:00Z", "app": "admin", "environment": null, "event": "suspend", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null},
  {"id": 8, "at": "2026-12-20T10:10:01Z", "app": "admin", "environment": null, "event": "resume", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null}
]
```

Если `suspend` и `resume` завершились между вызовами `access.login_lookup` и `access.login_finish`, вход получает `401`, событие `login_denied` с причиной `changed`.

### Отзыв

```sql
SELECT access.admin_set_state('maria', 'revoke');
-- ok
SELECT access.admin_set_state('maria', 'resume');
-- invalid_state
SELECT access.admin_create('maria', 'Мария', '$scrypt$ln=14,r=8,p=5$ZXhhbXBsZS1zYWx0LTAwMg$nIb9s+3x6Ipf/mjIneqBog2SgxrlBd8vTMJelBc0DuU');
-- ERROR: 23505
```

После отзыва `state = 'revoked'`, `access_version = 3`, `suspension_seq = 2`. Свежий статус:

```json
{
  "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61",
  "state": "revoked",
  "access_version": 3,
  "suspension_seq": 2,
  "is_test": false,
  "environment": null,
  "expires_at": null,
  "messages_allowed": null
}
```

- Защищённые запросы получают `401 unauthorized`, потоки закрываются, незавершённая работа отменяется.
- Вход с верным паролем получает `401 invalid_credentials`. `access.login_lookup` возвращает строку, `access.login_finish` записывает отказ с причиной `revoked`.
- Для новой выдачи админка создаёт запись с другим логином.

Журнал:

```json
[
  {"id": 9, "at": "2026-12-20T10:20:00Z", "app": "admin", "environment": null, "event": "revoke", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "ok", "reason": null},
  {"id": 10, "at": "2026-12-20T10:21:00Z", "app": "chat", "environment": "stage", "event": "login_denied", "account_id": "3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61", "result": "denied", "reason": "revoked"}
]
```

### Тестовый пользователь

Исполнитель QA создаёт пароль генератором из раздела [«Пароль и хеш»](#пароль-и-хеш), вычисляет хеш и вызывает функцию:

```sql
SELECT * FROM access.create_test_user('stage', 1, '$scrypt$ln=14,r=8,p=5$ZXhhbXBsZS1zYWx0LTAwMw$Fjh9C4LKnfTvxE25kUtb1jimfK4LaImYGrNWnjMXR7g');
```

```json
{
  "account_id": "9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38",
  "login": "test-9d2e4b7a1c3f4a8e",
  "expires_at": "2026-12-20T11:00:00Z"
}
```

- Фикстура входит в чат `stage` и получает `201`. Сеанс действует до `2026-12-20T11:00:00Z`.
- Статус для чата `stage`:

```json
{
  "account_id": "9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38",
  "state": "active",
  "access_version": 1,
  "suspension_seq": 0,
  "is_test": true,
  "environment": "stage",
  "expires_at": "2026-12-20T11:00:00Z",
  "messages_allowed": 1
}
```

- Запрос с `model = "image"` получает `429 quota_exceeded`. Провайдер не вызван. Одно разрешённое сообщение остаётся доступным.
- Запрос «Нарисуй кота» с `model = "auto"` получает `202`. Классификатор возвращает `intent = "image"`. Задание завершается с ошибкой `quota_exceeded` без вызова генератора изображений. Следующее сообщение получает `429 quota_exceeded` до обращения к провайдеру.
- Вход в чат `prod` и в фабрику получает `401 invalid_credentials`. Для этих ролей запись невидима, `access.login_lookup` возвращает ноль строк.
- `access.account_status('9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38')` под ролью `chat_prod` возвращает ноль строк.

Исполнитель отзывает запись:

```sql
SELECT access.revoke_test_user('9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38');
-- true
SELECT access.revoke_test_user('9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38');
-- false
SELECT access.revoke_test_user('3f6c1a2e-8b4d-4e7f-9a15-2c7d9e0b4a61');
-- false
```

Журнал:

```json
[
  {"id": 11, "at": "2026-12-20T10:30:00Z", "app": "qa_runner", "environment": "stage", "event": "create", "account_id": "9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38", "result": "ok", "reason": null},
  {"id": 12, "at": "2026-12-20T10:30:05Z", "app": "chat", "environment": "stage", "event": "login", "account_id": "9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38", "result": "ok", "reason": null},
  {"id": 13, "at": "2026-12-20T10:30:20Z", "app": "chat", "environment": "prod", "event": "login_denied", "account_id": null, "result": "denied", "reason": "unknown_login"},
  {"id": 14, "at": "2026-12-20T10:30:30Z", "app": "factory", "environment": null, "event": "login_denied", "account_id": null, "result": "denied", "reason": "unknown_login"},
  {"id": 15, "at": "2026-12-20T10:31:00Z", "app": "qa_runner", "environment": "stage", "event": "revoke", "account_id": "9d2e4b7a-1c3f-4a8e-b6d0-5e7f2a9c1b38", "result": "ok", "reason": null}
]
```

После отзыва или истечения срока прежние пароль и cookie не действуют.

### Недоступный реестр

База PostgreSQL остановлена.

Вход в чат:

```http
HTTP/1.1 503 Service Unavailable
Content-Type: application/json
```

```json
{
  "code": "access_unavailable",
  "message": "Проверка доступа временно недоступна. Повторите позже.",
  "retryable": true,
  "operation_id": "op_7f4b2d0e5a6c43b1d9e8f2a3b4c5d6e7"
}
```

Попытка неудачной не считается, cookie не выдаётся.

Защищённый запрос:

- Чат, `GET /api/conversations`. Сеансы чата лежат в той же PostgreSQL, поэтому чтение сеанса не выполняется и ответ `503 access_unavailable` при любом сохранённом статусе.
- Фабрика, `GET /api/tasks`, и QA Studio, `GET /api/runs`. Сеанс хранится в реестре, поэтому ответ `503 access_unavailable`. После восстановления реестра сеанс продолжает действовать.

Поток SSE:

- Чат: подключение к `GET /api/runs/{id}/events` получает `503 access_unavailable`, потому что база сеансов недоступна.
- Фабрика и QA Studio: подключение к `GET /api/events` получает `503 access_unavailable`.
- Открытый поток во всех приложениях закрывается при ближайшей проверке по таймеру, не позже чем через 7 секунд, без следующих событий. Повторное подключение проверяется по тем же правилам и после восстановления продолжает с `Last-Event-ID`.

Выход: все приложения отвечают `503 access_unavailable`. Сеанс и cookie остаются, выход нужно повторить после восстановления базы.

Журнал в этом случае не пополняется.

## Общие примеры проверки пароля

Файл [`password-examples.json`](password-examples.json) содержит:

| Поле | Содержание |
|---|---|
| `scrypt` | Параметры `n`, `ln`, `r`, `p`, `dklen`, `salt_bytes` |
| `hash_pattern` | Шаблон строки хеша без якорей |
| `login_pattern` | Шаблон логина без якорей |
| `verify` | Примеры проверки: `name`, `password`, `hash`, `valid` |
| `rejected_hashes` | Строки хеша, которые отклоняются без вычисления: `name`, `hash` |
| `logins` | Примеры нормализации: `name`, `input`, `lookup`. `lookup` равно значению, которое передаётся в `access.login_lookup` |

Пароли примеров учебные, соли фиксированные: `example-salt-001`, `example-salt-002`, `example-salt-003`. Пример `decomposed-unicode` записан через последовательности `\u0438\u0306`, чтобы редактор не заменил его составной формой.

Кто читает файл:

- Тест [`test_contract_examples.py`](../tests/test_contract_examples.py) пересчитывает каждый пример через `hashlib.scrypt`, проверяет отклоняемые строки и нормализацию логина.
- Тест [`test_passwords.py`](../tests/test_passwords.py) проверяет на тех же примерах модуль [`access/passwords.py`](../passwords.py). Модуль импортируют админка `QA-1.3` и исполнитель QA `QA-2.4`. Фабрика и будущий `apps/qa` лежат в том же репозитории и в своих подэтапах решают, импортировать модуль или повторить проверку.
- Чат лежит в другом репозитории и общий код не получает. В `QA-1.4` он повторяет проверку пароля и нормализацию логина у себя и подтверждает совпадение поведения копией файла примеров.
- Фабрика и будущий `apps/qa` читают файл по относительному пути из `vibe-studio`, копия им не нужна.
- Чат читает копию `apps/chat/contracts/password-examples.json` в `vibe-chat-app`.
- Тест `QA-1.2` проверяет списком `rejected_hashes` ограничение `CHECK` базы.

Копия в `vibe-chat-app` побайтово равна каноническому файлу. Копия обновляется в том же изменении, что и канонический файл. Команда из каталога `final-project`:

```fish
cp vibe-studio/access/contracts/password-examples.json vibe-chat-app/apps/chat/contracts/password-examples.json
```

Расхождение обнаруживает тест `test_contract_examples.py`:

- Если задана `VIBE_CHAT_APP_DIR`, копия ищется в этом каталоге. Отсутствие каталога или файла считается ошибкой.
- Если переменная не задана, копия ищется в соседнем каталоге `../vibe-chat-app`. Тест пропускается с сообщением, только если соседнего каталога нет. Если каталог есть, а файла нет, это ошибка.
- Задание `access` в [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) получает копию `vibe-chat-app` в соседнем каталоге, задаёт `VIBE_CHAT_APP_DIR` и выполняет сверку в каждом PR и при `push` в `main`.

Запуск из каталога `vibe-studio`:

```fish
uv run --no-project --python 3.12 --with 'psycopg[binary]>=3.3.6' -m unittest discover -s access/tests -v
```

Тесту `test_registry.py` нужен работающий Docker и загруженный образ `postgres:17-alpine`. Тест запускает собственный контейнер с меткой `vibe.access.test` на свободном порту `127.0.0.1`, не загружает образ и удаляет контейнер после прогона. Без Docker тест завершается ошибкой, а не пропускается. Тест `test_admin.py` запускает такой же контейнер и дополнительно требует `openssl`, `lsof` и `uv`.

## Что не проверено

| Что | Где проверяется |
|---|---|
| Время ответа на неверный логин и неверный пароль одинаково в пределах разброса `scrypt` | `QA-1.4` |
| Два одновременных первых входа дают один профиль | `QA-1.4`, `QA-2.2`, `QA-5.3` |
| Отмена задания чата после быстрых `suspend` и `resume` | `QA-1.5` |
| Настройки доверенного прокси фабрики и QA Studio за Caddy | `QA-2.9`, `QA-5.9` |
| Создание схем и владельцев под ролью `postgres` Supabase, `search_path` ролей | `QA-8.1` |
| Значение `session_user` в отдельном подключении session pooler под каждой ролью | `QA-8.1` |
| Отказ в чтении таблиц реестра через pooler | `QA-8.1` |
| Подключение админки к внешней базе по TLS с `sslrootcert=system` или сертификатом Supabase | `QA-8.1` |
