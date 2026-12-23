# Installation, updates, and removal

[Русская версия](ru/installation.md)

Choose an existing project directory. Both installers support the current directory and a dry run. Preview the changes before first installation and before updating. [Windows, Linux, and macOS commands](../README.md#quick-installation)

Installation adds three project skills: `orchestrator`, `openrouter-key-balance`, and `project-planner`. It creates `.codex-orchestrator/manifest` and inserts a section in `AGENTS.md` between `<!-- codex-orchestrator:begin -->` and `<!-- codex-orchestrator:end -->`. The manifest records the version, SHA-256 hashes of that section and the seventeen managed files, and whether `AGENTS.md` existed beforehand. A repeat installation updates only unmodified managed content. The key check is invoked independently: installation never performs it.

The project retains control of `.codex/config.toml`, custom roles, and other skills. The installers handle existing `AGENTS.md` files in UTF-8, with or without a BOM and with LF or CRLF line endings; they preserve bytes outside the managed section. For UTF-16, agree on an encoding conversion with the project owner first. If `AGENTS.override.md` overrides the root `AGENTS.md`, add the invocation rule manually to the active file or use the explicit skills selector.

Before writing, the installer backs up affected files in a separate `.codex-orchestrator/backups/operation.*` directory. Backups remain available after removal and reinstallation. Keep local backups out of published project files: they may contain earlier instructions. A temporary `.codex-orchestrator.lock` directory coordinates concurrent installer operations. Wait for the operation to finish before editing managed files.

## Manual installation and migration

1. Check that none of `.agents/skills/orchestrator/`, `.agents/skills/openrouter-key-balance/`, or `.agents/skills/project-planner/` already belongs to another installation. Copy all three skill directories from the distribution, preserving their paths.
2. Add the rule from `scripts/agents-block.md` to the active `AGENTS.md`. Start a new session at the project root.
3. For manual removal, delete only the skill files you copied and only the rule you added. A manual installation has no manifest.

The installers stop if they find an existing skill without a manifest. To migrate, back up the old skill directory and rule, then compare them with the distribution. Manually clear the standard skill path and remove the old rule **after** backing up and comparing. Run the installer; review and reapply your customizations separately.

## Install from a single prompt

The [installation prompt](../INSTALL_PROMPT.md) contains the package and installers. Codex unpacks the distribution in a temporary directory, previews the changes, and applies the same checks as a script installation. To update, use the next version's prompt or the installer from its distribution. To remove the skill, obtain the distribution scripts and pass the same target project.

## Manifest compatibility

Preview and rerun the new installer to migrate a `codex-orchestrator/1`, `/2`, `/3`, `/4`, or `/5` manifest. It checks for conflicts before recording all seventeen files in a `codex-orchestrator/6` manifest. When installing fresh or upgrading from /1 or /2, if an unmanaged `.agents/skills/openrouter-key-balance/` directory already exists, even if empty, the installer stops rather than adopting it. On a fresh installation or an upgrade from /1 through /4 the same protection applies to `.agents/skills/project-planner/`, and upgrading from /1 through /5 refuses to overwrite any pre-existing unmanaged file under `.agents/skills/orchestrator/references/`. Back up the directory and compare its contents before resolving the conflict. Removing an older installation with the new uninstaller leaves that unmanaged directory alone. Use the new uninstaller after upgrading. The `planning`, `imports`, `plans`, `runs`, and `stats` directories and backups remain after removal.

Add `.codex-orchestrator/` and `.codex-orchestrator.lock/` to the target project's local Git exclusions. Snapshots contain source code, assignments, and reports. The installer does not change your Git ignore rules. The [OpenRouter guide](openrouter.md) covers additional requirements. Installing without OpenRouter does not require a key.
