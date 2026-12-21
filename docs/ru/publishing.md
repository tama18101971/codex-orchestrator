# Подготовка к публикации

[English version](../publishing.md)

Текущая версия: `0.12.0`. Укажите одинаковую версию в `VERSION` (для установщиков) и `SKILL_VERSION` в `.agents/skills/orchestrator/scripts/orchestrator.py` (для журнала запусков). Обновите версию в обеих версиях README и руководства по выпуску, внесите согласованные записи в английскую и русскую истории изменений. После последних правок пакета пересоберите **оба** автономных установочных промпта командой `python -B tests/build_install_prompt.py`. Для тестов нужны Python 3.11+ и PyYAML. Установщикам Python не требуется.

## Локальная проверка перед выпуском

Из корня репозитория в Windows с Windows PowerShell и PowerShell 7:

```powershell
python -B tests/test_runtime.py
python -B tests/test_openrouter_key_balance.py
python -B tests/test_budget_provider.py
python -B tests/test_budget_runs.py
python -B tests/test_planbundle.py
python -B tests/test_project_planner.py
python -B tests/test_installers.py --shell powershell.exe --other-shell pwsh
python -B tests/build_install_prompt.py --check
```

Тесты исполнения и скиллов используют фикстуры или локальные заглушки и не обращаются к платным провайдерам. Тесты установки работают во временных проектах; проверка промптов сравнивает оба встроенных пакета с исходниками, ничего не перезаписывая. Проверьте код завершения каждой команды. [CI](../../.github/workflows/test.yml) запускает эти проверки на Windows, Linux и macOS. Перед созданием тега проверьте CI именно для отмечаемого коммита, а результат проверки в самом Codex укажите отдельно. Успешный CI не подтверждает доступ к конкретной модели.

## Проверка документации

Для всех существующих и будущих скиллов проекта действует одно правило: исполняемые инструкции, имена команд, флаги и встроенные сообщения скриптов пишем на английском. В диалоге отвечаем и объясняем ошибки на языке пользователя. Команды, имена полей и коды ошибок не переводим.

При изменении публичной документации вместе обновляем основную английскую страницу и её полный русский перевод в `docs/ru/`. В начале английской страницы ставим относительную ссылку «Русская версия», в переводе — ссылку «English version» обратно. Перед выпуском проверяем обе ссылки, ссылки на разделы и примеры.

**Описание GitHub**

> Universal multi-agent orchestrator skill for OpenAI Codex with dynamic model selection, configurable reasoning, independent code review and controlled Git workflow.

**Topics**

`codex`, `openai`, `ai-agents`, `multi-agent`, `agent-skills`, `subagents`, `orchestrator`, `coding-agents`, `developer-tools`.

**Лицензия**

Проект распространяется по лицензии MIT. Правообладатель — Dmitriy Gorin. [LICENSE](../../LICENSE)

Перед первой публикацией проверьте состав коммита, выполните CI и согласуйте создание удалённого репозитория и публикацию.
