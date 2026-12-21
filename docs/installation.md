# Installation, updates, and removal

[Русская версия](ru/installation.md)

Choose an existing project directory. Both installers support the current directory and a dry run. Preview the changes before first installation and before updating. [Windows, Linux, and macOS commands](../README.md#quick-installation)

Installation adds six skill files, creates `.codex-orchestrator/manifest`, and inserts a section in `AGENTS.md` between `<!-- codex-orchestrator:begin -->` and `<!-- codex-orchestrator:end -->`. A repeat installation replaces only the managed section and skill files whose contents match their recorded hashes. The manifest stores the version, SHA-256 hashes of the section and six files, and whether `AGENTS.md` existed before installation.

The project retains control of `.codex/config.toml`, custom roles, and other skills. The installers handle existing `AGENTS.md` files in UTF-8, with or without a BOM and with LF or CRLF line endings; they preserve bytes outside the managed section. For UTF-16, agree on an encoding conversion with the project owner first. If `AGENTS.override.md` overrides the root `AGENTS.md`, add the invocation rule manually to the active file or use the explicit skills selector.

Before writing, the installer backs up affected files in a separate `.codex-orchestrator/backups/operation.*` directory. Backups remain available after removal and reinstallation. Keep local backups out of published project files: they may contain earlier instructions. A temporary `.codex-orchestrator.lock` directory coordinates concurrent installer operations. Wait for the operation to finish before editing managed files.

## Manual installation and migration

1. Check that the name `orchestrator` is free. Copy the six files from `.agents/skills/orchestrator/`, preserving their paths.
2. Add the rule from `scripts/agents-block.md` to the active `AGENTS.md`. Start a new session at the project root.
3. For manual removal, delete the six files you copied and only the rule you added. A manual installation has no manifest.

The installers stop if they find an existing skill without a manifest. To migrate, back up the old skill directory and rule, then compare them with the distribution. Manually clear the standard skill path and remove the old rule **after** backing up and comparing. Run the installer; review and reapply your customizations separately.

## Install from a single prompt

The [installation prompt](../INSTALL_PROMPT.md) contains the package and installers. Codex unpacks the distribution in a temporary directory, previews the changes, and applies the same checks as a script installation. To update, use the next version's prompt or the installer from its distribution. To remove the skill, obtain the distribution scripts and pass the same target project.

## Manifest compatibility

Preview and rerun the installer from the new version. It reads a legacy `codex-orchestrator/1` manifest with three file hashes, checks for conflicts, and writes a `codex-orchestrator/2` manifest with six file hashes. The additional files in the skill are `scripts/orchestrator.py`, `scripts/provider.py`, and `scripts/workspace.py`. Use the new installer for subsequent removal. The `plans`, `runs`, and `stats` directories and backups remain after removal.

Add `.codex-orchestrator/` and `.codex-orchestrator.lock/` to the target project's local Git exclusions. Snapshots contain source code, assignments, and reports. The installer does not change your Git ignore rules. The [OpenRouter guide](openrouter.md) covers additional requirements. Installing without OpenRouter does not require a key.
