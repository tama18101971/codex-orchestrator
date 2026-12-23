"""Build the standalone installation prompt from the release payload."""
import argparse
import base64
import hashlib
from io import BytesIO
from pathlib import Path
import textwrap
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SKILL = Path(".agents/skills/orchestrator")
BALANCE = Path(".agents/skills/openrouter-key-balance")
FILES = [
    Path("VERSION"),
    SKILL / "SKILL.md",
    SKILL / "agents/openai.yaml",
    SKILL / "references/models.md",
    *(SKILL / "scripts" / name for name in ("orchestrator.py", "provider.py", "workspace.py")),
    *(BALANCE / name for name in ("SKILL.md", "agents/openai.yaml", "scripts/check_balance.py")),
    SKILL / "scripts/planbundle.py",
    *(Path(".agents/skills/project-planner") / name for name in ("SKILL.md", "agents/openai.yaml", "scripts/planner.py")),
    *(SKILL / "references" / name for name in ("openrouter.md", "host-checks.md", "recovery.md", "planbundle.md")),
    *(Path("scripts") / name for name in (
        "agents-block.md", "install.ps1", "install.sh", "uninstall.ps1", "uninstall.sh",
    )),
]


def build():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for relative in FILES:
            entry = ZipInfo(relative.as_posix())
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, (ROOT / relative).read_bytes(), ZIP_DEFLATED, compresslevel=9)
    return buffer.getvalue()


def render(payload, language="en"):
    encoded = base64.b64encode(payload).decode("ascii")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if language == "en":
        introduction = f"""# Install Codex Orchestrator {version} in the current project

[Русская версия](docs/ru/INSTALL_PROMPT.md)

Work as an ordinary Codex agent. Install the project-local skills into an existing target directory. Unless the user specifies another directory, use the current project root. Resolve and report its absolute path. Read the applicable AGENTS.md files. For a Git project, use read-only commands to find the root and record status, staged and unstaged diffs, and new files.

Preserve project rules, other skills, roles, and Codex settings. Do not start subagents, switch models, change Codex or Git configuration, use the network, or install dependencies. Use the attached package for this version. It contains standalone installers, the AGENTS.md rule, and seventeen files for the orchestrator, manual OpenRouter key balance checker, and project planner. The invocation in the installation report is an example for later, not a command to run now. Communicate with the user in their language. Keep commands, flags, paths, and code unchanged.

1. Copy all lines of the single base64 block, unmodified, into payload.b64 in a new temporary directory outside the project. Decode it to package.zip using standard tools: [Convert]::FromBase64String and [IO.File]::WriteAllBytes in PowerShell, base64 --decode (GNU) or base64 -D (macOS) in Bash.
2. Verify the SHA-256 of package.zip. Expected: {hashlib.sha256(payload).hexdigest()}. Use Get-FileHash, sha256sum, or shasum -a 256. If the digest differs, stop and request the complete, intact prompt.
3. Extract the ZIP into a new subdirectory of the same temporary directory with Expand-Archive (PowerShell) or unzip (Bash). Inspect the package and chosen installer before running them. Request sandbox permission for the target directory if required.
4. Preview with scripts/install.ps1 -Project and -DryRun in PowerShell or bash scripts/install.sh --project and --dry-run. Pass the resolved absolute path as a separate argument. Show the plan. On conflicts with an existing skill or local edits, stop and state what must be preserved or agreed. If the preview is clean, repeat the command without the dry-run flag.
5. Check the seventeen installed files, the allow_implicit_invocation: false policy for each skill, exactly one block between codex-orchestrator:begin and codex-orchestrator:end in AGENTS.md, and the version in .codex-orchestrator/manifest. For Git projects, inspect final status. Report the result and backup path. Suggest opening a new session at the project root and show an example: $orchestrator model=luna effort=high iterations=0 -- Describe the project using README.md. Note that model availability depends on the environment. State which checks actually ran. Do not execute the example during installation."""
    elif language == "ru":
        introduction = f"""# Установи Codex Orchestrator {version} в текущий проект

[English version](../../INSTALL_PROMPT.md)

Работай как обычный агент Codex. Подготовь установку двух локальных скиллов в существующий целевой каталог. Считай целью корень текущего проекта, если пользователь не назвал другой каталог. Определи и сообщи его абсолютный путь. Прочитай действующие AGENTS.md. Для проекта с Git используй команды чтения, чтобы определить корень и зафиксировать статус, staged и unstaged diff и новые файлы.

Сохрани проектные правила, другие Skills, роли и настройки Codex. Не запускай субагентов, не переключай модель, не меняй настройки Codex или Git, не используй сеть и не устанавливай зависимости. Используй приложенный пакет этой версии. Пакет содержит самостоятельные установщики, правило AGENTS.md и семнадцать файлов трёх скиллов: оркестратора, ручной проверки лимита ключа OpenRouter и планировщика проекта. Название команды вызова в отчёте является примером после установки. Общайся с пользователем на его языке. Не переводи команды, флаги, пути и код.

1. Скопируй строки из единственного блока base64 в файл payload.b64 в новом временном каталоге за пределами проекта. Сохрани каждую строку полностью. Преобразуй содержимое в package.zip стандартными средствами. В PowerShell используй [Convert]::FromBase64String и [IO.File]::WriteAllBytes. В Bash используй base64 --decode (GNU) либо base64 -D (macOS).
2. Сверь SHA-256 файла package.zip. Ожидаемое значение — {hashlib.sha256(payload).hexdigest()}. Используй Get-FileHash, sha256sum или shasum -a 256. При несовпадении остановись и попроси полный, неповреждённый текст промпта.
3. Распакуй ZIP в новый подкаталог того же временного каталога. Подходят Expand-Archive в PowerShell и unzip в Bash. Просмотри содержимое пакета и выбранный установщик перед запуском. Если разрешение песочницы требуется для целевого каталога, запроси его.
4. Запусти scripts/install.ps1 с -Project и -DryRun в PowerShell или bash scripts/install.sh с --project и --dry-run. Передай вычисленный абсолютный путь отдельным аргументом. Покажи план. Если есть конфликт с существующим Skill или локальными правками, остановись и сообщи, что именно нужно сохранить или согласовать. При чистом плане повтори команду без флага предварительного просмотра.
5. Проверь семнадцать установленных файлов, политику allow_implicit_invocation: false для всех трёх скиллов и единственный блок с маркерами codex-orchestrator:begin и codex-orchestrator:end в AGENTS.md и версию в .codex-orchestrator/manifest. Для Git-проекта прочитай итоговый статус. Сообщи результат и путь резервной копии. Предложи открыть новую сессию в корне проекта и показать пример команды $orchestrator model=luna effort=high iterations=0 -- Describe the project using README.md. Укажи, что доступность модели зависит от среды. Отдельно укажи, какие проверки действительно выполнены. Не запускай пример в ходе установки."""
    else:
        raise ValueError(f"Unknown prompt language: {language}")
    return f"""{introduction}

```base64
{textwrap.fill(encoded, width=76)}
```
"""


PROMPTS = {"en": ROOT / "INSTALL_PROMPT.md", "ru": ROOT / "docs/ru/INSTALL_PROMPT.md"}


def checked_payload(language="en"):
    prompt = PROMPTS[language].read_text(encoding="utf-8")
    encoded = prompt.split("```base64\n", 1)[1].split("\n```", 1)[0]
    payload = base64.b64decode("".join(encoded.splitlines()), validate=True)
    if render(payload, language) != prompt:
        raise ValueError("Unexpected installation prompt text or checksum.")
    with ZipFile(BytesIO(payload)) as archive:
        if archive.namelist() != [path.as_posix() for path in FILES]:
            raise ValueError("Unexpected files in the installation prompt.")
        for path in FILES:
            if archive.read(path.as_posix()) != (ROOT / path).read_bytes():
                raise ValueError(f"Stale installation prompt payload: {path}")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the committed prompt")
    options = parser.parse_args()
    if options.check:
        try:
            english = checked_payload("en")
            if checked_payload("ru") != english:
                raise ValueError("The English and Russian packages differ.")
        except (IndexError, ValueError, OSError, BadZipFile) as error:
            parser.exit(1, f"{error}\nRun python tests/build_install_prompt.py.\n")
    else:
        payload = build()
        for language, prompt in PROMPTS.items():
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_bytes(render(payload, language).encode("utf-8"))


if __name__ == "__main__":
    main()
