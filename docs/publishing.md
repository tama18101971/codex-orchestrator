# Подготовка к публикации

Текущая версия — `0.10.1`. При выпуске обновите `VERSION` для установщиков и `SKILL_VERSION` в `orchestrator.py` для журнала. После изменения пакета пересоберите `INSTALL_PROMPT.md` командой `python tests/build_install_prompt.py` и запустите проверки. GitHub Actions проверяет форматы, соответствие промпта дистрибутиву, жизненный цикл установки и тесты исполнения без сетевых запросов. Для тестов нужны Python 3.11+ и PyYAML. Установщикам Python не требуется.

**Описание GitHub**

> Universal multi-agent orchestrator skill for OpenAI Codex with dynamic model selection, configurable reasoning, independent code review and controlled Git workflow.

**Topics**

`codex`, `openai`, `ai-agents`, `multi-agent`, `agent-skills`, `subagents`, `orchestrator`, `coding-agents`, `developer-tools`.

**Лицензия**

Проект распространяется по лицензии MIT. Правообладатель — Dmitriy Gorin. [LICENSE](../LICENSE)

Перед первой публикацией проверьте состав коммита, выполните CI и согласуйте создание удалённого репозитория и публикацию.
