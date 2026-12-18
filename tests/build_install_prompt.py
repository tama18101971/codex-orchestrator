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
FILES = [
    Path("VERSION"),
    SKILL / "SKILL.md",
    SKILL / "agents/openai.yaml",
    SKILL / "references/models.md",
    *(SKILL / "scripts" / name for name in ("orchestrator.py", "provider.py", "workspace.py")),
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


def render(payload):
    encoded = base64.b64encode(payload).decode("ascii")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    return f"""# Установи Codex Orchestrator {version} в текущий проект

Работай как обычный агент Codex. Подготовь установку локального Skill в существующий целевой каталог. Считай целью корень текущего проекта, если пользователь не назвал другой каталог. Определи и сообщи его абсолютный путь. Прочитай действующие AGENTS.md. Для проекта с Git используй команды чтения, чтобы определить корень и зафиксировать статус, staged и unstaged diff и новые файлы.

Сохрани проектные правила, другие Skills, роли и настройки Codex. Не запускай субагентов, не переключай модель, не меняй настройки Codex или Git, не используй сеть и не устанавливай зависимости. Используй приложенный пакет этой версии. Пакет содержит самостоятельные установщики, правило AGENTS.md и шесть файлов Skill с единым реестром моделей. Название команды вызова в отчёте является примером после установки.

1. Скопируй строки из единственного блока base64 в файл payload.b64 в новом временном каталоге за пределами проекта. Сохрани каждую строку полностью. Преобразуй содержимое в package.zip стандартными средствами. В PowerShell используй [Convert]::FromBase64String и [IO.File]::WriteAllBytes. В Bash используй base64 --decode (GNU) либо base64 -D (macOS).
2. Сверь SHA-256 файла package.zip. Ожидаемое значение — {hashlib.sha256(payload).hexdigest()}. Используй Get-FileHash, sha256sum или shasum -a 256. При несовпадении остановись и попроси полный, неповреждённый текст промпта.
3. Распакуй ZIP в новый подкаталог того же временного каталога. Подходят Expand-Archive в PowerShell и unzip в Bash. Просмотри содержимое пакета и выбранный установщик перед запуском. Если разрешение песочницы требуется для целевого каталога, запроси его.
4. Запусти scripts/install.ps1 с -Project и -DryRun в PowerShell или bash scripts/install.sh с --project и --dry-run. Передай вычисленный абсолютный путь отдельным аргументом. Покажи план. Если есть конфликт с существующим Skill или локальными правками, остановись и сообщи, что именно нужно сохранить или согласовать. При чистом плане повтори команду без флага предварительного просмотра.
5. Проверь шесть установленных файлов, политику allow_implicit_invocation: false и единственный блок с маркерами codex-orchestrator:begin и codex-orchestrator:end в AGENTS.md и версию в .codex-orchestrator/manifest. Для Git-проекта прочитай итоговый статус. Сообщи результат и путь резервной копии. Предложи открыть новую сессию в корне проекта и показать пример команды $orchestrator model=luna effort=high iterations=0 -- Опиши назначение проекта по README.md. Укажи, что доступность модели зависит от среды. Отдельно укажи, какие проверки действительно выполнены. Не запускай пример в ходе установки.

```base64
{textwrap.fill(encoded, width=76)}
```
"""


def checked_payload():
    prompt = (ROOT / "INSTALL_PROMPT.md").read_text(encoding="utf-8")
    encoded = prompt.split("```base64\n", 1)[1].split("\n```", 1)[0]
    payload = base64.b64decode("".join(encoded.splitlines()), validate=True)
    if render(payload) != prompt:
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
    prompt = ROOT / "INSTALL_PROMPT.md"
    if options.check:
        try:
            checked_payload()
        except (IndexError, ValueError, OSError, BadZipFile) as error:
            parser.exit(1, f"{error}\nRun python tests/build_install_prompt.py.\n")
    else:
        prompt.write_bytes(render(build()).encode("utf-8"))


if __name__ == "__main__":
    main()
