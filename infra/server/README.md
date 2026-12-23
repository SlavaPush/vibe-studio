# Сервер фабрики и QA Studio

Каталог содержит файлы для одного сервера Ubuntu 24.04. На сервере работают API фабрики, три процесса QA Studio и Caddy. Обе панели открываются на одном домене: `/factory/` и `/qa/`. Адрес домена без пути перенаправляет на `/factory/`. Вход общий. Чаты работают на Render, PostgreSQL находится в Supabase.

| Файл | Назначение |
|---|---|
| `Caddyfile` | Маршруты панелей и сертификат Let's Encrypt |
| `systemd/` | Четыре службы, обновление копий репозиториев и дополнение к службе `caddy` |
| `env/` | Образцы файлов окружения |
| `deploy.sh` | Установка версии, обновление и возврат |
| `active.py` | Поиск незавершённой работы. Его вызывает `deploy.sh` |

Скрипт `deploy.sh` не меняет брандмауэр, не создаёт пользователей и не записывает секреты.

Команды на сервере выполняются в `bash` от пользователя `deploy`, если не указано другое.

## Службы и права

| Служба | Пользователь | Группа `docker` | Порт | Куда может писать |
|---|---|---|---|---|
| `factory-api` | `factory` | Да | `127.0.0.1:8001` | `/var/lib/vibe/factory` |
| `qa-api` | `qa-api` | Нет | `127.0.0.1:8003` | Только временные файлы |
| `qa-planner` | `qa-planner` | Нет | Нет | Только временные файлы |
| `qa-runner` | `qa-runner` | Да | Нет | `/var/lib/vibe/qa` |
| `qa-repos.timer` | `qa-planner` | Нет | Нет | `/var/lib/vibe/repos` |

- Пользователь `deploy` имеет `sudo` и состоит в группе `docker`. Он собирает код и образы.
- Группа `docker` даёт права уровня `root`. Разделение пользователей не защищает от взлома `factory-api` или `qa-runner`.
- Служба `qa-api` получает дополнительную группу `qa-runner`, чтобы читать доказательства. Поэтому группе `qa-runner` нельзя открывать файлы с секретами.
- Файлы `/etc/vibe/*.env` читает systemd от имени `root` до запуска службы. Владелец файлов `root:root`, права `0600`. При других правах на файлы служб `deploy.sh` завершается ошибкой.

| Каталог | Владелец | Права | Содержимое |
|---|---|---|---|
| `/opt/vibe` | `deploy:deploy` | `0755` | `vibe-studio`, `vibe-chat-e2e`, Python и журнал `deploys.log` |
| `/etc/vibe` | `root:root` | `0755` | Файлы окружения, ключи двух GitHub App, сертификат Supabase |
| `/var/lib/vibe/factory` | `factory:factory` | `0700` | Базы SQLite, рабочая область, отчёты |
| `/var/lib/vibe/qa` | `qa-runner:qa-runner` | `0750` | Каталоги `attempts` и `researches`. Их создаёт исполнитель |
| `/var/lib/vibe/repos` | `qa-planner:qa-planner` | `0750` | Копии `vibe-chat-app` и `vibe-chat-e2e` |

Обработчик планирования читает commit чата из локальной копии. Если commit в ней нет, задача получает состояние `failed`. Поэтому таймер `qa-repos.timer` обновляет копии каждую минуту. Копии должны принадлежать `qa-planner`: Git отказывается обновлять репозиторий другого пользователя.

Исполнитель читает Git только в команде `catalog`. Ей нужна копия `/opt/vibe/vibe-chat-e2e`, в которую `deploy.sh` загружает commit тестов. Репозиторий чата исполнитель не читает: SHA сборки он получает из реестра сред и сверяет с ответом `/api/version`. Доступ к `/var/lib/vibe/repos` ему не нужен.

Каталог каждой попытки имеет права `0750`, поэтому `qa-api` читает доказательства через группу `qa-runner`. Файл `users.json` и каталог исследования доступны только `qa-runner`. Путь `/var/lib/vibe/qa` задан в `systemd/qa-api.service` и `qa-runner.env`, значения должны совпадать. При другом пути или других правах API не найдёт файл и навсегда отметит доказательство как скрытое.

## Первая установка

До начала нужны:

- пользователи и каталоги из таблиц выше;
- Docker Engine не ниже 28.0, Caddy, Git, Node.js 24 в `/usr/bin/node`, `uv`, `curl` и клиент PostgreSQL 17;
- закрытые для всех, кроме владельца, порты 22 и 443;
- запись A домена с адресом сервера.

Пакет Caddy запускает службу сразу после установки. Остановите её до выпуска сертификата:

```bash
sudo systemctl disable --now caddy
```

### 1. Получить код

```bash
git clone https://github.com/SlavaPush/vibe-studio.git /opt/vibe/vibe-studio
```

```bash
git clone https://github.com/SlavaPush/vibe-chat-e2e.git /opt/vibe/vibe-chat-e2e
```

```bash
sudo -u qa-planner git clone https://github.com/SlavaPush/vibe-chat-app.git /var/lib/vibe/repos/vibe-chat-app
```

```bash
sudo -u qa-planner git clone https://github.com/SlavaPush/vibe-chat-e2e.git /var/lib/vibe/repos/vibe-chat-e2e
```

Переключите `/opt/vibe/vibe-studio` на commit, который содержит `infra/server`. Команды ниже выполняются из этого каталога.

```bash
cd /opt/vibe/vibe-studio && git switch --detach <SHA vibe-studio>
```

### 2. Создать файлы окружения

Команда перезаписывает файлы. Выполняйте её только при первой установке.

```bash
for name in caddy factory qa-api qa-planner qa-runner; do sudo install -m 0600 "infra/server/env/$name.env.example" "/etc/vibe/$name.env"; done
```

Скопировать открытый сертификат Supabase:

```bash
sudo install -m 0644 /var/lib/vibe/repos/vibe-chat-app/apps/chat/infra/prod-ca-2021.crt /etc/vibe/prod-ca-2021.crt
```

Секреты вводит только владелец. Не отправляйте их в переписку и не передавайте в аргументах команд. Для каждого файла выполните `sudoedit`, например:

```bash
sudoedit /etc/vibe/factory.env
```

| Файл | Секреты |
|---|---|
| `factory.env` | `FACTORY_REGISTRY_URL`, `RENDER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` |
| `qa-api.env` | `DATABASE_URL` с ролью `qa_api` |
| `qa-planner.env` | `DATABASE_URL` с ролью `qa_runner`, `QA_ANTHROPIC_API_KEY`, `QA_OPENAI_API_KEY` |
| `qa-runner.env` | `DATABASE_URL` с ролью `qa_runner` |
| `factory-app.pem` | Закрытый ключ GitHub App фабрики |
| `qa-app.pem` | Закрытый ключ GitHub App QA Studio |

Форма строки подключения:

```text
postgresql://<роль>.<ref проекта>:<пароль>@aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=/etc/vibe/prod-ca-2021.crt
```

Нужен порт `5432`. Обработчик и исполнитель держат блокировки базы в течение всего сеанса, порт `6543` для этого не подходит. Со строкой, в которой указан порт `6543`, исполнитель не запустится.

В `qa-runner.env` добавьте в конец строки подключения параметры keepalive:

```text
&keepalives_idle=60&keepalives_interval=10&keepalives_count=5
```

Исполнитель держит два подключения. Через второе он выполняет попытки, а в свободное время раз в 30 секунд проверяет замеры сред. Балансировщик перед pooler может закрыть такое соединение: у AWS Network Load Balancer предел простоя по умолчанию 350 секунд. Linux по умолчанию отправляет первый keepalive через 7200 секунд, а с этими параметрами через 60. Если соединение всё же закрыто, следующий запуск получит `blocked`, и его нужно создать заново.

В `qa-runner.env` задайте также `QA_STAGE_HOST` и `QA_PROD_HOST`: имена узлов Render без схемы и порта. Нужны оба значения, они должны отличаться и совпадать с адресами в реестре сред.

Ключ GitHub App фабрики владелец передаёт через `scp` и устанавливает командой:

```bash
sudo install -o root -g factory -m 0640 <файл ключа> /etc/vibe/factory-app.pem && rm <файл ключа>
```

Ключ GitHub App QA Studio передайте с Mac в домашний каталог на сервере:

```bash
scp <файл ключа на Mac> <пользователь>@<адрес сервера>:qa-app.pem
```

Затем на сервере установите ключ и удалите переданную копию:

```bash
sudo install -o root -g qa-planner -m 0640 ~/qa-app.pem /etc/vibe/qa-app.pem && rm ~/qa-app.pem
```

Файл `qa-app.pem` читает только служба `qa-planner`. Не добавляйте других пользователей в группу `qa-planner`. Переменные `QA_GITHUB_APP_ID`, `QA_GITHUB_APP_INSTALLATION_ID` и `QA_GITHUB_APP_PRIVATE_KEY_PATH` задаются только в `qa-planner.env`. Ключ читается при запуске, поэтому после его замены перезапустите `qa-planner`. Если задана только часть переменных или ключ не читается, служба завершается с ошибкой. Причина видна в журнале `qa-planner`.

### 3. Подготовить сеть исполнителя

```bash
docker network inspect qa-egress >/dev/null 2>&1 || docker network create -o com.docker.network.bridge.enable_icc=false qa-egress
```

### 4. Собрать версию

Если миграции уже применены с Mac, выполните:

```bash
infra/server/deploy.sh --migrations-applied <SHA vibe-studio> <SHA vibe-chat-e2e>
```

Чтобы применить миграции с сервера, используйте параметр `--migrate`. Скрипт выполняет миграции реестра и QA Studio в одной транзакции. Пароль роли `postgres` запрашивает `psql`, на сервере он не сохраняется. Роли, схемы и строки `access.applications` должны существовать.

```bash
infra/server/deploy.sh --migrate 'postgresql://postgres.<ref проекта>@aws-0-eu-central-1.pooler.supabase.com:5432/postgres?sslmode=verify-full&sslrootcert=/etc/vibe/prod-ca-2021.crt' <SHA vibe-studio> <SHA vibe-chat-e2e>
```

Скрипт устанавливает службы, но не включает их. При следующих вызовах он останавливает и запускает только включённые службы.

При каждом вызове скрипт записывает каталог тестов. Для этого в `qa-runner.env` уже должна быть строка подключения. Если каталог прочитать нельзя, скрипт завершается ошибкой, прежняя запись каталога сохраняется. В конце скрипт показывает готовность QA Studio. При первой установке он предупредит, что замеров сред нет: они появятся в шаге 6.

### 5. Получить сертификат

Порт 80 нужен для выпуска и каждого продления сертификата. Через порт 80 Caddy отвечает только на проверку Let's Encrypt и перенаправляет остальные запросы на HTTPS. Порт 443 остаётся закрытым, поэтому панели посторонним недоступны.

1. Для пробного выпуска задайте в `/etc/vibe/caddy.env` переменную `ACME_CA` со значением из образца. Так ошибка настройки не израсходует лимит рабочих сертификатов.
2. Владелец временно открывает порт 80 для всех в панели Timeweb и в UFW:

   ```bash
   sudo ufw allow 80/tcp
   ```

3. Запустите Caddy и дождитесь в журнале строки `certificate obtained successfully`:

   ```bash
   sudo systemctl enable --now caddy
   ```

   ```bash
   sudo journalctl -u caddy -f
   ```

4. Удалите `ACME_CA` из файла и перезапустите Caddy. Снова дождитесь строки о получении сертификата:

   ```bash
   sudo systemctl restart caddy
   ```

5. Закройте порт 80 в UFW и в панели Timeweb:

   ```bash
   sudo ufw delete allow 80/tcp
   ```

Caddy начинает продление, когда остаётся примерно треть срока сертификата. К этому времени снова откройте порт 80 и перезапустите Caddy. Срок действия показывает команда:

```bash
openssl s_client -connect 127.0.0.1:443 -servername <домен> </dev/null 2>/dev/null | openssl x509 -noout -enddate
```

После изменения `Caddyfile` или `caddy.env` используйте `restart`. Команда `reload` не работает: интерфейс управления Caddy выключен.

### 6. Запустить службы

1. Убедитесь, что фабрика на Mac не работает с тем же репозиторием GitHub.
2. Запустите API и обновление копий:

   ```bash
   sudo systemctl enable --now qa-api qa-repos.timer
   ```

3. Выполните по одной попытке `smoke` на каждой среде до запуска службы `qa-runner`. Попытка проверяет образ тестов, сеть исполнителя и записывает первый замер среды. При работающей службе эти команды завершаются с сообщением «исполнитель уже работает». Функция `runner` запускает команду исполнителя с его окружением и не выводит секреты. Перед проверкой среды откройте её адрес `/healthz` и дождитесь ответа: сервис Render Free засыпает через 15 минут, а исполнитель его пока не будит (`S-2`).

   ```bash
   runner() { sudo systemd-run --quiet --pipe --wait --collect --uid=qa-runner -p EnvironmentFile=/etc/vibe/qa-runner.env -p WorkingDirectory=/opt/vibe/vibe-studio /opt/vibe/vibe-studio/apps/qa/api/.venv/bin/python -B infra/local/run_attempt.py "$@"; }
   ```

   ```bash
   runner stage --test-sha <SHA vibe-chat-e2e>
   ```

   ```bash
   runner prod --test-sha <SHA vibe-chat-e2e>
   ```

4. Запустите обработчик и фабрику:

   ```bash
   sudo systemctl enable --now qa-planner factory-api
   ```

5. Запустите исполнитель. Установленная версия должна содержать проверку SNI в `infra/local/proxy.mjs` (`S-7`). Без неё код в контейнере попытки может открыть через прокси соединение TLS с именем второй среды, поэтому службу не включайте. Заголовок `Host` внутри TLS прокси не видит и после `S-7`. Следующая команда должна вывести число больше нуля:

   ```bash
   grep -c servername /opt/vibe/vibe-studio/infra/local/proxy.mjs
   ```

   ```bash
   sudo systemctl enable --now qa-runner
   ```

   Через 10 минут простоя создайте запуск в панели. Он должен завершиться без `blocked`: так проверяется, что соединение с базой сохранилось.

6. Проверьте готовность QA Studio. Установка не завершена, пока эта команда не вернёт код 0:

   ```bash
   runner check
   ```

   Команда только читает базу и работает при запущенной службе `qa-runner`. Она выводит SHA каталога, число сценариев и замер текущей версии каждой среды. Если каталога нет или замер не подтверждён, код возврата 1. Что делать в этом случае, описано в разделе «Проверка».

## Проверка

Готовность QA Studio показывает команда `runner check`. Функция `runner` определена в шаге 6 первой установки, в новом сеансе SSH её нужно определить снова.

| Вывод | Что сделать |
|---|---|
| `Каталог: не записан` | Выполнить `runner catalog --test-sha <SHA vibe-chat-e2e>`. SHA указан в последней строке `/opt/vibe/deploys.log`. Если команда завершилась ошибкой, исправить причину из сообщения |
| `не зарегистрирована` | Зарегистрировать среду в реестре |
| `замера нет` или `получен commit неизвестен` | Проверить, что служба `qa-runner` работает и адрес `/api/version` среды отвечает. Подождать минуту и повторить проверку |
| `получен commit <SHA>` | На сервисе Render работает другая сборка. Сверить её с записью реестра. После исправления замер обновится сам |

После регистрации новой версии среды ручные команды не нужны. Свободный исполнитель каждые 30 секунд читает `/api/version` сред, у которых нет подтверждённого замера текущей версии. Если исполнитель занят попыткой, замер появится после неё. Если служба остановлена, замера не будет, и новые задачи на этой среде недоступны.

Остальные проверки:

1. Состояние служб:

   ```bash
   systemctl status factory-api qa-api qa-planner qa-runner qa-repos.timer caddy --no-pager
   ```

2. Ответы через Caddy. Ожидаются `302`, `200`, `401`, `200`, `200`. Первый адрес перенаправляет на `/factory/`:

   ```bash
   for path in "" qa/ qa/api/me factory/ factory/api/health; do curl -s -o /dev/null -w "%{http_code} $path\n" "https://<домен>/$path"; done
   ```

3. В браузере войдите в одну панель и откройте другую: второй вход не требуется. Измените задачу и убедитесь, что панель обновилась без перезагрузки страницы. После выхода обе панели требуют вход.
4. В ответах `/factory/api/release-queue` и `/factory/api/prod-releases` поле `configuration_error` пустое.
5. Служба `qa-api` не читает чужие секреты и не имеет доступа к Docker. Обе команды должны завершиться ошибкой `Permission denied`:

   ```bash
   sudo -u qa-api cat /etc/vibe/factory.env /etc/vibe/qa-planner.env /etc/vibe/qa-runner.env /etc/vibe/factory-app.pem /etc/vibe/qa-app.pem
   ```

   ```bash
   sudo -u qa-api curl -sS --unix-socket /run/docker.sock http://localhost/version
   ```

6. С компьютера с другим внешним адресом проверьте, что порты закрыты, в том числе по IPv6. Docker может обходить правила UFW, поэтому проверка с самого сервера недостаточна.
7. Перезагрузите сервер и повторите пункты 1 и 2.

Журнал службы:

```bash
sudo journalctl -u factory-api -n 100 --no-pager
```

## Обновление

1. Сделайте копию данных. Команды копирования готовит задача `S-5`.
2. Запишите текущие SHA из последней строки `/opt/vibe/deploys.log`.
3. Запустите обновление:

   ```bash
   infra/server/deploy.sh <SHA vibe-studio> <SHA vibe-chat-e2e>
   ```

Скрипт выполняет действия в таком порядке:

1. Проверяет права на файлы, рабочие копии и наличие обоих commit. Недостающие commit загружает из GitHub.
2. Сравнивает миграции. Если они отличаются, требует `--migrate` или `--migrations-applied`.
3. Ищет незавершённую работу фабрики и QA Studio. Если она есть, выводит список и завершается без изменений.
4. Останавливает включённые службы, переключает код, обновляет зависимости, панели и образы.
5. Применяет миграции, если указан `--migrate`.
6. Устанавливает службы и `Caddyfile`, записывает каталог тестов, запускает службы и проверяет их ответы.
7. Добавляет SHA и идентификаторы образов в `/opt/vibe/deploys.log`.
8. Показывает готовность QA Studio. Если каталога или замера нет, выводит предупреждение, но не завершается ошибкой.

После слияния нового теста в `vibe-chat-e2e` выполните обновление с новым SHA тестов. До обновления планы и запуски используют прежний SHA.

Во время сборки панели недоступны.

Незавершённой считается и операция с неизвестным исходом. Сначала сверьте её состояние в GitHub, Render или у провайдера модели. Параметр `--force` отключает проверку. Используйте его, только если перезапуск безопасен. Если GitHub App QA Studio не настроена, публикации остаются в состоянии `requested` и тоже останавливают обновление.

Скрипт не проверяет задачи, которые ждут решения человека, слота или проверок GitHub. Перезапуск их не прерывает.

## Возврат

Укажите прежние SHA из `/opt/vibe/deploys.log`:

```bash
infra/server/deploy.sh <прежний SHA vibe-studio> <прежний SHA vibe-chat-e2e>
```

Если обновление остановилось после остановки служб, скрипт выводит готовую команду возврата.

Возврат кода не отменяет миграции PostgreSQL и изменения схемы SQLite фабрики. Если миграции отличаются, сначала убедитесь, что прежний код работает с новой схемой, затем добавьте `--migrations-applied`. Если код несовместим, восстановите данные из копии.

Скрипт запускается из текущей рабочей копии. Возвращаться можно только к commit, который содержит `infra/server`.
