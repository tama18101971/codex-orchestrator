# Codex Orchestrator 0.13.0

[Русская версия](docs/ru/README.md)

Codex Orchestrator installs three skills in your project for Codex Desktop: use `$project-planner` to turn an idea into a specification, `$orchestrator` to execute and review staged work, and `$openrouter-key-balance` to check a key’s remaining allowance. Run them in the target repository; other repositories keep their own plans and checkpoints.

When you invoke `$orchestrator`, the primary model plans the stages, assigns one executor at a time, and independently reviews its work. A built-in Codex subagent edits the project itself: its changes are already in the working tree when review starts. An OpenRouter executor edits a separate copy. Only accepted changes in allowed paths are applied to the project.

For multi-stage tasks, you can [resume a saved plan](docs/usage.md#from-task-to-acceptance). If you need to change the host project before accepting an OpenRouter result, see [Refreshing the base before verification](docs/usage.md#refreshing-the-base-before-verification).

To check the remaining USD allowance on your OpenRouter key, invoke the separate [`$openrouter-key-balance` skill](docs/openrouter.md#check-a-keys-remaining-limit) (checks only the key's own cap, not the account balance). Checking the key does not start an executor. For paid OpenRouter tasks, automatic balance and limit protection is enabled by default with a `0.50` USD reserve (except `:free` models unless you set `reserve_usd`); see [automatic budget pause](docs/openrouter.md#automatic-budget-pause) and session-only `OPENROUTER_MANAGEMENT_KEY` setup. Use `$orchestrator status` or `$orchestrator resume` in the same repository, even in a new chat.

For an idea that needs design decisions, start with [`$project-planner`](docs/project-planner.md). It interviews you in your language and saves a repo-local specification. Approving a plan does not import it, start a worker, or authorize spending.

## Examples

```text
$project-planner
$openrouter-key-balance
$orchestrator status
$orchestrator luna Explain how this project works
$orchestrator provider=openai model=sol effort=high iterations=2 -- Implement UART
$orchestrator provider=openrouter model=mistralai/mistral-5-flash effort=high -- Add an overflow test
$orchestrator provider=openrouter model=z-ai/glm-5.3-flash endpoint=crusoe/fp4 effort=low -- Inspect README.md
$orchestrator provider=openrouter model=recursive/flint-v1.1:free -- Check timer handling
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md endpoint=stepfun/fp8 iterations=4
```

Commands, flags, and field names stay in English. Write the task in the language you use in the conversation; the skill replies in that language, including explanations and errors.

Model availability depends on the catalog and your account. Explicitly choosing a paid model authorizes its use for the whole task, including fixes. For a free run, specify an available ID ending in `:free`. The orchestrator does not automatically substitute another model. [Command reference and examples](docs/usage.md) · [OpenRouter setup and key checks](docs/openrouter.md)

For a multi-stage task, the orchestrator creates a Markdown plan. The executor works through the items up to a checkpoint; the orchestrator accepts the changes together or returns feedback. The executor receives the task, not the parent chat history. With OpenRouter, file contents read by the executor and tool output may reach an external provider.

## Requirements

The built-in executor requires Codex with support for skills and subagents, and access to the selected model. Python 3.11+ tracks state and statistics for both providers. Without Python, only the built-in executor is supported: manage stages manually, without automatic statistics. OpenRouter also requires Git, a compatible Codex CLI executable, sandbox support, and the `OPENROUTER_API_KEY` environment variable (plus optional session-only `OPENROUTER_MANAGEMENT_KEY` to monitor account credits via `GET /api/v1/credits`; without it, keys with no spend limit pause with `no_key_limit`). The control script uses the Python standard library. The PowerShell 5.1/7 and Bash installers work offline without Python. On Unix they require standard utilities, including `sha256sum` or `shasum`.

## Quick installation

To install from GitHub you need Git and access to the repository. For a private repository, configure Git authentication before cloning. Run the following in the directory where you want to keep a separate copy of the installer. Pass an **existing target project directory** to `-Project` or `--project`.

**Windows PowerShell**

```powershell
git clone https://github.com/tama18101971/codex-orchestrator.git
Set-Location -LiteralPath 'codex-orchestrator'
.\scripts\install.ps1 -Project 'C:\Projects\My project' -DryRun
.\scripts\install.ps1 -Project 'C:\Projects\My project'
```

**Linux and macOS**

```bash
git clone https://github.com/tama18101971/codex-orchestrator.git
cd codex-orchestrator
bash scripts/install.sh --project "$HOME/projects/My project" --dry-run
bash scripts/install.sh --project "$HOME/projects/My project"
```

After installation, open a new Codex session at the root of the target project.

**Install from a prompt:** Copy the entire [INSTALL_PROMPT.md](INSTALL_PROMPT.md) into a new Codex session in the target project. The prompt contains an offline copy of the distribution and uses the same installers.

[Architecture and isolation boundaries](docs/architecture.md) · [Statistics and experiment results](docs/statistics.md)

## Update and uninstall

In the cloned repository run `git pull --ff-only`, then repeat the install command for the same project. Run the uninstall commands below from the clone as well. The installed version appears in `.codex-orchestrator/manifest` and the script's output. The installer retains backups of files it changes in `.codex-orchestrator/backups/`.

```powershell
.\scripts\uninstall.ps1 -Project 'C:\Projects\My project' -DryRun
.\scripts\uninstall.ps1 -Project 'C:\Projects\My project'
```

```bash
bash scripts/uninstall.sh --project "$HOME/projects/My project" --dry-run
bash scripts/uninstall.sh --project "$HOME/projects/My project"
```

## Troubleshooting

If the command is not recognized, open a new session at the project root and check `AGENTS.md`, `AGENTS.override.md`, and the path to the skill. If the model is unavailable, choose a full ID and reasoning level from your client's list. If the installer reports a conflict, save your copy and compare the files before uninstalling or updating. [Common problems](docs/troubleshooting.md)

[Changelog](CHANGELOG.md) · [Preparing a release](docs/publishing.md)

[Preview and import a PlanBundle](docs/planbundle.md) to create a ready run from a separately approved revision without starting a worker.
