# Research and engineering practices

Ссылки из предыдущего обсуждения — отправные точки для повторной проверки актуальных API, лицензий, версий и ограничений перед реализацией. Практический сравнительный benchmark не проводился.

| Инструмент | Назначение | Решение |
|---|---|---|
| [Playwright Test Agents](https://playwright.dev/docs/test-agents) | Planner, Generator, Healer | Изучить официальные подходы, адаптировать к своему графу |
| [Playwright best practices](https://playwright.dev/docs/best-practices) | Семантические локаторы, изоляция | Основной стандарт |
| [Playwright MCP](https://github.com/microsoft/playwright-mcp) | Browser exploration, accessibility tree | P0, проверить безопасность и интеграцию |
| [Playwright Trace Viewer](https://playwright.dev/docs/trace-viewer) | Воспроизводимые доказательства | P0 |
| [Stagehand](https://github.com/browserbase/stagehand) | Гибрид AI/browser automation | Альтернатива, не обязательна |
| [LangGraph](https://langchain-ai.github.io/langgraph/) | Durable orchestration | Переиспользовать после аудита |
| [LangSmith](https://www.langchain.com/langsmith-platform) | Observability/evals агентов | Опционально, privacy review |
| [Promptfoo](https://www.promptfoo.dev/) | AI/LLM evals, security checks | P1 |
| [axe-core](https://github.com/dequelabs/axe-core) | Accessibility | P1, не заменяет ручную проверку |
| [k6](https://grafana.com/docs/k6/latest/) | Load testing | Позже, согласованные лимиты |
| [Lighthouse](https://developer.chrome.com/docs/lighthouse/) | Performance | Позже |
| [Pact](https://docs.pact.io/) | Consumer-driven contracts | Позже |
| [Schemathesis](https://schemathesis.readthedocs.io/) | Property-based API testing | Позже |
| [OWASP ZAP](https://www.zaproxy.org/) | Security testing | Только разрешённые среды |
| [Stryker](https://stryker-mutator.io/) | Mutation testing | Позже |
| [Microsoft AI testing guidance](https://learn.microsoft.com/en-us/azure/well-architected/ai/test) | AI quality practices | Изучить |
| [Launchable predictive selection](https://help.launchableinc.com/features/predictive-test-selection/faq/) | Test impact / predictive selection | Концептуальный ориентир |

## Практики
- Test pyramid: unit/integration остаются в продукте, E2E для критических пользовательских потоков, API для быстрых граничных проверок. Не переносить всё в браузер.
- AI exploration отделять от детерминированного execution. Изолировать тесты, данные, версии, избегать произвольных sleeps, использовать auto-wait и проверяемые assertions.
- Visual regression: стабильные viewport/fonts/data, утверждённые baseline; AI объясняет diff, но не утверждает его автоматически.
- Regression selection: сначала правила и mapping, затем статистика; периодический полный прогон; измерять пропущенные дефекты.
- LLM evals: фиксированный dataset, версия prompt/model/config, формальные проверки прежде judge, повторные прогоны для стохастики, человеческая калибровка judge; измерять TTFT, tokens/sec, ошибки, стоимость и качество отдельно.
- Нагрузочные тесты: k6, пороги p95/p99, throughput/error rate, согласованные лимиты и отдельное окружение. Не нагрузить production или платные провайдеры без разрешения.
- Self-healing: не ослаблять смысл тестов; проверять на дефектной и исправленной версии.
- Human-in-the-loop: требования, изменения бизнес-ожиданий, критические риски и доступы.

## Источники текущего проекта
https://github.com/SlavaPush/vibe-studio/blob/main/README.md
https://github.com/SlavaPush/vibe-studio/blob/main/apps/chat/README.md
https://github.com/SlavaPush/vibe-studio/blob/main/apps/office/README.md
https://github.com/SlavaPush/vibe-studio/blob/main/apps/office/policies/paths.yaml
