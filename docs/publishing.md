# Подготовка к публикации

Текущая версия — `0.11.0`. При выпуске обновите `VERSION` для установщиков и `SKILL_VERSION` в `orchestrator.py` для журнала. После изменения пакета пересоберите `INSTALL_PROMPT.md` командой `python tests/build_install_prompt.py` и запустите проверки. GitHub Actions проверяет форматы, соответствие промпта дистрибутиву, жизненный цикл установки и тесты исполнения без сетевых запросов. Для тестов нужны Python 3.11+ и PyYAML. Установщикам Python не требуется.

## Локальная проверка перед выпуском

Из корня репозитория в Windows с Windows PowerShell и PowerShell 7:

```powershell
python tests/test_runtime.py
python tests/test_installers.py --shell powershell.exe --other-shell pwsh
python tests/build_install_prompt.py --check
```

Первая команда проверяет протокол и переходы состояний без реального провайдера; вторая устанавливает и удаляет Skill во временных проектах; третья сверяет встроенный пакет с текущими файлами без перегенерации. Проверяйте код завершения каждой команды. Набор платформ CI, включая Unix-установщики, указан в [workflow](../.github/workflows/test.yml). Успех локальных проверок не подтверждает доступ к конкретной модели и не создаёт релиз.

**Описание GitHub**

> Universal multi-agent orchestrator skill for OpenAI Codex with dynamic model selection, configurable reasoning, independent code review and controlled Git workflow.

**Topics**

`codex`, `openai`, `ai-agents`, `multi-agent`, `agent-skills`, `subagents`, `orchestrator`, `coding-agents`, `developer-tools`.

**Лицензия**

Проект распространяется по лицензии MIT. Правообладатель — Dmitriy Gorin. [LICENSE](../LICENSE)

Перед первой публикацией проверьте состав коммита, выполните CI и согласуйте создание удалённого репозитория и публикацию.
