# Codex Orchestrator 0.11.0

[English version](../../README.md)

Локальный Skill для Codex Desktop. Основная модель ведёт этапы, даёт задание одному исполнителю за раз и независимо проверяет результат. Штатный субагент Codex работает в самом проекте: его правки уже в рабочем дереве к моменту ревью. Исполнитель OpenRouter работает в отдельной копии: только принятые изменения из разрешённых путей переносятся в проект.

Для многоэтапной задачи можно [продолжить сохранённый план](usage.md#от-задания-до-приёмки). Если проверка на хосте потребовала правки проекта до приёмки результата OpenRouter, см. [обновление базы перед проверкой](usage.md#обновление-базы-перед-проверкой).

## Примеры

```text
$orchestrator luna Объясни устройство проекта
$orchestrator provider=openai model=sol effort=high iterations=2 -- Реализуй UART
$orchestrator provider=openrouter model=mistralai/mistral-5-flash effort=high -- Добавь тест переполнения
$orchestrator provider=openrouter model=z-ai/glm-5.3-flash endpoint=crusoe/fp4 effort=low -- Изучи README.md
$orchestrator provider=openrouter model=recursive/flint-v1.1:free -- Проверь обработку таймера
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md endpoint=stepfun/fp8 iterations=4
```

Команды, флаги и имена полей остаются на английском. Пишите задание на языке диалога: скилл отвечает на нём, в том числе когда объясняет ошибки.

Модели в примерах зависят от каталога и доступа аккаунта. Явный выбор платной модели разрешает запросы для всей задачи, включая исправления. Для бесплатного запуска укажите доступный ID с `:free`. Автоматической замены модели нет. [Справочник параметров и примеры](usage.md) · [Настройка OpenRouter и проверка ключа](openrouter.md)

Для нескольких этапов оркестратор создаёт Markdown-план, а исполнитель выполняет последовательность пунктов до контрольной точки. На проверке оркестратор принимает группу изменений либо возвращает замечания. Передаётся задание без истории родительского чата. При работе через OpenRouter содержимое прочитанных исполнителем файлов и вывод инструментов могут поступить внешнему провайдеру.

## Требования

Для штатного исполнителя нужны Codex с поддержкой Skills и субагентов и доступ к выбранной модели. Python 3.11+ ведёт состояние и статистику для обоих провайдеров. Без Python возможен только штатный режим: этапы ведутся вручную, автоматической статистики нет. Для OpenRouter дополнительно нужны Git, совместимый исполняемый файл Codex CLI, поддержка изоляции и переменная окружения `OPENROUTER_API_KEY`. Управляющий скрипт использует стандартную библиотеку. Установщики для PowerShell 5.1/7 и Bash работают офлайн без Python. В Unix нужны стандартные утилиты, включая sha256sum или shasum.

## Быстрая установка

Для установки из GitHub нужны Git и доступ к репозиторию. Если репозиторий закрытый, настройте аутентификацию Git перед клонированием. Выполните команды из каталога, где будет храниться отдельная копия установщика. В `Project` или `--project` укажите существующий каталог проекта, в который хотите установить Skill.

**Windows PowerShell**

```powershell
git clone https://github.com/tama18101971/codex-orchestrator.git
Set-Location -LiteralPath 'codex-orchestrator'
.\scripts\install.ps1 -Project 'C:\Projects\Мой проект' -DryRun
.\scripts\install.ps1 -Project 'C:\Projects\Мой проект'
```

**Linux и macOS**

```bash
git clone https://github.com/tama18101971/codex-orchestrator.git
cd codex-orchestrator
bash scripts/install.sh --project "$HOME/projects/Мой проект" --dry-run
bash scripts/install.sh --project "$HOME/projects/Мой проект"
```

После установки откройте новую сессию Codex в корне целевого проекта.

**Через промпт**. Скопируйте весь [INSTALL_PROMPT.md](INSTALL_PROMPT.md) в новую сессию Codex, открытую в целевом проекте. Промпт содержит офлайн-копию пакета и использует те же установщики.

[Архитектура и границы изоляции](architecture.md) · [Статистика и эксперимент](statistics.md)

## Обновление и удаление

В клонированном репозитории выполните `git pull --ff-only`, затем повторите команду установки для того же проекта. Команды удаления ниже также выполняются из клонированного репозитория. Версия видна в `.codex-orchestrator/manifest` и сообщении скрипта. Резервные копии изменяемых файлов остаются в `.codex-orchestrator/backups/`.

```powershell
.\scripts\uninstall.ps1 -Project 'C:\Projects\Мой проект' -DryRun
.\scripts\uninstall.ps1 -Project 'C:\Projects\Мой проект'
```

```bash
bash scripts/uninstall.sh --project "$HOME/projects/Мой проект" --dry-run
bash scripts/uninstall.sh --project "$HOME/projects/Мой проект"
```

## Если возникла проблема

Если команда не распознаётся, начните новую сессию в корне проекта и проверьте `AGENTS.md`, `AGENTS.override.md` и путь к Skill. Если модель недоступна, выберите полный ID и reasoning из списка вашего клиента. Если установщик сообщает о конфликте, сохраните свою версию файла и проведите сверку до удаления или обновления. [Типичные проблемы](troubleshooting.md)

[История версий](CHANGELOG.md) · [Подготовка к публикации](publishing.md)
