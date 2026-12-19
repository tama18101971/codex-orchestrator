# Codex Orchestrator 0.4.0

При [продолжении плана OpenRouter](docs/usage.md#от-задания-до-приёмки) можно закрепить или сменить `endpoint`. Новая настройка действует со следующего запуска исполнителя. Без явного выбора сохраняется прежний маршрут.

В 0.3.1 исправлен учёт Pytest при запуске через абсолютный путь к Python в PowerShell. Если результат не подтверждён, причину можно посмотреть в `report.check_diagnostics`. [Как читать результаты проверок](docs/statistics.md#проверка-показаний).

Для OpenRouter можно [закрепить маршрут](docs/openrouter.md#выбор-endpoint) через `endpoint=crusoe/fp4`. Выбор сохраняется на всех этапах и при исправлениях. Без параметра действует стандартная маршрутизация OpenRouter.

Заблокированный этап OpenRouter можно [передать на ревью по независимым проверкам](docs/usage.md) через `review ID --independent`. Исходный отчёт сохранится. Для прерванного этапа доступны `review ID` и `fix ID`. При продолжении плана можно явно изменить лимит исправлений.

Локальный Skill для Codex Desktop. Основная модель из текущей сессии планирует работу и проверяет результат. Один выбранный исполнитель изучает исходники, пишет код, собирает проект и запускает тесты. Поддерживаются штатные субагенты Codex и модели OpenRouter. Авторизация ChatGPT и глобальная конфигурация Codex остаются прежними.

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

Модели в примерах зависят от каталога и доступа аккаунта. Явный выбор платной модели разрешает запросы для всей задачи, включая исправления. Для бесплатного запуска укажите доступный ID с `:free`. Автоматической замены модели нет. [Справочник параметров и примеры](docs/usage.md) · [Настройка OpenRouter и проверка ключа](docs/openrouter.md)

Для нескольких этапов оркестратор создаёт Markdown-план, а исполнитель выполняет последовательность пунктов до контрольной точки. На проверке оркестратор принимает группу изменений либо возвращает замечания. Передаётся задание без истории родительского чата. При работе через OpenRouter содержимое прочитанных исполнителем файлов и вывод инструментов могут поступить внешнему провайдеру.

## Требования

Для прежнего режима нужны Codex с Skills и встроенными субагентами, доступ к выбранной модели. Для OpenRouter нужны также Python 3.11+, Git, совместимый исполняемый файл Codex CLI, поддержка изоляции и переменная окружения `OPENROUTER_API_KEY`. Управляющий скрипт использует стандартную библиотеку. Установщики для PowerShell 5.1/7 и Bash работают офлайн без Python. В Unix нужны стандартные утилиты, включая sha256sum или shasum.

## Быстрая установка

Для установки нужен Git и доступ к приватному репозиторию на GitHub. Настройте аутентификацию GitHub для Git перед клонированием. Выполните команды из каталога, где будет храниться отдельная копия установщика. В `Project` или `--project` укажите существующий каталог проекта, в который хотите установить Skill.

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

[Архитектура и границы изоляции](docs/architecture.md) · [Статистика и эксперимент](docs/statistics.md)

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

Если команда не распознаётся, начните новую сессию в корне проекта и проверьте `AGENTS.md`, `AGENTS.override.md` и путь к Skill. Если модель недоступна, выберите полный ID и reasoning из списка вашего клиента. Если установщик сообщает о конфликте, сохраните свою версию файла и проведите сверку до удаления или обновления. [Типичные проблемы](docs/troubleshooting.md)

[История версий](CHANGELOG.md) · [Подготовка к публикации](docs/publishing.md)

В 0.2.1 добавлена проверка фактических вызовов команд OpenRouter, обработка пояснений перед JSON и показания счётчика ключа. Для этапов без редактирования оркестратор задаёт пустой scope. [Особенности PlatformIO и Windows](docs/openrouter.md).
