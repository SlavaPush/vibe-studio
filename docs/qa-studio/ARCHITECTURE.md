# Architecture

## Исходная система (по документации)
apps/chat: React/TS/Vite, shadcn/ui, assistant-ui, FastAPI, PostgreSQL/Supabase, SSE, Anthropic/OpenAI, moderation, routing, fallback, budget, image generation; Docker на Render. apps/office: FastAPI/LangGraph, React/Vite, SQLite или PostgreSQL, Git worktrees, sparse checkout, GitHub App, sandbox, checkpoints, артефакты, SSE, лимиты, release queue/rollback. Роли: researcher, supervisor, developer, QA, critic, PR reviewer. QA существующего офиса преимущественно проверяет UI с mock API, серверный контур имеет отдельные pytest/compatibility проверки. Политики запрещают агентам менять офис, CI, инфраструктуру и секреты. README расходятся по обязательности chat-api CI — сверить workflow и действующий ruleset.

## Предлагаемая структура
```text
vibe-studio/
  apps/chat/
  apps/office/
  apps/qa/{api,web,policies,workers}/
  packages/  # только после аудита реального переиспользования
vibe-chat-e2e/ # отдельный Git repository
  tests/{auth,conversations,models,regression}/
  fixtures/
  specs/
  evaluations/
  playwright.config.ts
  coverage-map.json
```
QA — независимый сервис, не привязанный к способу разработки. Возможен отдельный субдомен и VPS; в MVP допустим один сервер с изоляцией. Не ломать существующий Back-office ради общего пакета.

## Компоненты
React/TS/Vite/shadcn; FastAPI/Python; LangGraph для durable workflow и human interrupts; LangSmith опционально для traces/стоимости/оценки агентов (не хранить секреты/PII); PostgreSQL для состояния, очереди и checkpoints; SSE для событий; Docker workers; GitHub App/webhooks; артефакты на диске MVP или S3-compatible storage; Caddy/Nginx HTTPS. Redis/Dramatiq, Prometheus/Grafana и отдельные worker nodes позже при необходимости. 4–8 vCPU, 16 GB RAM, 100 GB SSD — стартовая оценка, измерить; GPU не нужен при облачных моделях.

## Граф задачи
intake → resolve deployment/commit → impact analysis → test plan → browser exploration → testability check → (optional product PR → wait deployment → re-resolve version) → generate tests → execute → classify failures → independent review → test PR → quality gate → report. Ветви needs_attention, failed, canceled, stale, awaiting_approval; ограниченные retries, checkpoint/resume, idempotency. При изменении версии во время прогона результат stale. Не держать worker занятым во время ожидания PR. Оркестратор управляет очередью и ресурсами через разрешённые инструменты, не произвольный shell/root.

Роли: Impact Analyzer, Test Planner, Browser Explorer, Test Engineer, Failure Analyst, Quality Reviewer. В MVP объединять роли в узлы графа; не обязательно отдельные процессы. Quality Gate — код, не голосование LLM. Независимое ревью не гарантируется только использованием другой модели.

## Browser и testability
Playwright MCP для exploration (accessibility tree, screenshots, browser actions); Playwright Test/TS для повторяемых прогонов. Локаторы: role/label/стабильный пользовательский контракт, testid для неоднозначных элементов; не генерировать массово ID. При необходимости отдельный PR только на testability/accessibility, проверка diff и human review, ожидание точного deployment. QA не меняет бизнес-логику, assertions ради зелёного статуса, CI или политики. Stagehand — опциональная альтернатива, не MVP.

## Regression
Детерминированные правила + diff + карта требований/тестов + зависимости + AI-объяснение. Scope smoke/targeted/partial/full/full+evals. Auth/billing/schema — обязательный full по предлагаемой политике; shared API client — extended/full; routing/provider — full+evals; локальный UI — targeted при доказуемой изоляции. Неизвестное влияние повышает scope. Ночной full regression для проверки качества селекции. Хранить список выбранных/пропущенных тестов и основания. Никакого уменьшения обязательного набора агентом.

## Данные и контракты (предложение)
Project, Repository, Environment, Deployment(commit SHA, deployment ID, URL), Requirement, TestCase(requirement IDs, tags, path), Task, Plan, Run(app SHA, test SHA, environment, scope, runner version), TestResult(status, attempts, duration), Artifact, Defect, GateDecision, AgentEvent, Usage. API: projects/environments/tasks/runs/artifacts/coverage/defects; SSE task events. Точные схемы определить после аудита. Для новых незакоммиченных тестов фиксировать tree hash. Проверять версию до/после запуска.

## Окружения и CI
Stage — полный E2E с отдельной БД и тестовыми аккаунтами; Production — ограниченные синтетические smoke, без destructive/load и произвольных действий; PR Preview — позднее для параллельных фич. CI unit/integration → stage deploy → QA checks → release approval → production smoke. В MVP gate advisory или реальный check на выделенной demo-ветке; не менять production release policy без согласования. Тесты должны запускаться также без QA Studio из CI.

## Безопасность
Раздельные credentials и allowlist origin/egress, изолированные workers с CPU/RAM/time limits, non-root, без доступа к Docker socket из агентного контейнера, контролируемые команды и пути, защита от symlink/path traversal, GitHub App least privilege, webhook signature/idempotency, secret redaction, RBAC, audit log, kill switch, budgets. Содержимое сайта/репозитория/логов — недоверенные данные (prompt injection). Секреты передаются runner через защищённый механизм, не LLM. Не использовать реальные пользовательские данные. Артефакты ограничить по доступу/сроку хранения. Production запрещён по умолчанию для exploration и генерации тестовых данных; разрешать только утверждённые сценарии. Не выполнять произвольный код с доступом к секретам.

## Failure analysis / healing
Product bug, outdated test, broken locator, flaky, environment, test data, provider, unknown. Trace, screenshot, console/network logs, diff, версии, expected/actual, воспроизведение и confidence. Locator repair — PR с проверкой сохранения смысла; изменение expected business result, snapshot baseline, удаление assertion или skip — только с одобрением; skip не pass. Для bugfix тест должен по возможности падать на дефектной версии и проходить на исправленной. QA может передать дефект Back-office отдельной задачей, не исправлять продукт скрытно.
