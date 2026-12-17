# Implementation plan

## Phase 0 — аудит (первое действие)
Проверить структуру, модели/промпты, graph state/checkpoints, task DB, SSE, GitHub integration, worktrees, sandbox, command/path policies, artifact API, release queue, UI, тесты и CI. Сверить README с кодом. Составить таблицу reuse/adapt/new с путями и тестами. Проверить текущий Stage/Render, доступные ресурсы VPS и права GitHub, не менять их. Согласовать решения ниже.

## Phase 1 — foundation (3–5 дней, ориентир)
apps/qa, DB schema, project/environment config, task lifecycle, runner isolation, Stage и тестовый репозиторий, минимальный UI и SSE. Проверка: обычный Playwright smoke на точном deployment, отчёт и trace.

## Phase 2 — agentic testing (4–6 дней)
Интеграция браузерного инструмента, planner/explorer/generator, структурированные ответы, budgets, worktree тестов, execution, PR. Проверка: задача превращается в полезный тест, запускаемый без AI.

## Phase 3 — intelligent QA (3–5 дней)
Impact rules, coverage map, failure classification, независимое ревью, quality gate, stale detection, audit, restart/cancel. Проверка: дефект блокирует релиз, исправление проходит; тест не ослабляется.

## Phase 4 — AI-specific (2–4 дня, P1)
Promptfoo, маленький набор версионированных evals, формальные assertions, повторные прогоны, калибровка LLM judge, сравнение версий, latency/cost. Testability PR при необходимости. Не отправлять PII в judge.

## Phase 5 — dashboard & demo (3–5 дней)
Реальные метрики, run details, artifacts, regression rationale, демонстрационный дефект и исправление, benchmark 5–10 задач, README запуска, видео/сценарий презентации при необходимости.

Суммарный исходный ориентир 15–25 рабочих дней для широкого MVP, не обязательство. P0 может быть быстрее; уточнить после аудита. Не начинать с красивого дашборда вместо реального runner. Каждый этап — небольшой PR, тесты, документация, критерии приёмки.

## Открытые решения
- Фактическая инфраструктура Stage, URL, отдельная БД, тестовые аккаунты и бюджеты; кто разрешает production smoke?
- Отдельная VM или существующая, доступные CPU/RAM, домен, TLS, storage/retention.
- Название и видимость test repo, GitHub App scopes, правила merge, release gate integration.
- Какие acceptance criteria являются источником истины; формат coverage map и test tags.
- Выбор моделей по ролям и бюджеты после benchmark; LangSmith допустим ли с точки зрения конфиденциальности?
- Использовать ли Playwright MCP напрямую или адаптер с более узким tool surface; проверить совместимость с LangGraph.
- Какой сценарий приоритетнее: скорость регресса, генерация тестов, AI evals или управление инфраструктурой? Уточнить с заинтересованными сторонами.

## Первое задание Codex
Прочитай этот комплект, исследуй текущий репозиторий без изменений, подготовь reuse matrix с конкретными файлами и рисками, предложи минимальный P0 backlog и первый PR. Не создавай все сервисы сразу. Сначала докажи запуск детерминированного теста на Stage с артефактами и идентификацией версии.
