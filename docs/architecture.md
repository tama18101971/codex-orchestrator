# Architecture and behavior checks

[Русская версия](ru/architecture.md)

`SKILL.md` defines the protocol, use of a single executor, and independent acceptance. `agents/openai.yaml` sets the display name and disables implicit invocation. `references/models.md` is the single reference for model aliases. The managed `AGENTS.md` block provides a fallback for loading the skill by command.

In the tested client, `spawn_agent` takes `model`, `reasoning_effort`, and `fork_turns="none"`. The orchestrator provides the necessary context in a self-contained assignment. If another client supports role selection, the built-in general-purpose role works provided there are no custom overrides. If dynamic spawning is unavailable, the skill can use an already configured role with the exact requested model and effort. A custom role can override both. [Subagent documentation](https://learn.chatgpt.com/docs/agent-configuration/subagents)

The primary model assigns stages in order to one active executor, checks the changes against the requirements, and returns issues for correction within the stage's fix limit. It reuses the session for related stages when possible and reports unresolved problems when it stops. Instructions and the primary agent's checks govern what the executor should do; the sandbox enforces actual filesystem permissions.

## Two execution modes

The skill selects the provider and spawns built-in subagents. Python does not emulate `spawn_agent`. The control script either produces an assignment for the built-in tool or launches an isolated CLI process. Both routes use the same report format, sequential stages, separate review, and a fix limit. The built-in executor works in the original project directory, subject to the instructions and the client's controls.

The external executor receives a copy of eligible working-tree files, **including uncommitted changes**. The baseline and stage working snapshot are kept in the stage directory under `.codex-orchestrator/runs/<id>/` for comparison and acceptance. In Git repositories, file selection uses `git ls-files` with standard exclusions for new files. Plain directories are traversed directly. The copy excludes `.git`, `.agents`, `.codex`, `AGENTS.md`, the orchestrator's own runtime data, common secret files, and build directories. See `SKIP` and `PRIVATE` in `workspace.py` for the precise lists. Symbolic links, junctions, and files with multiple hard links are unsupported. Allow space for both baseline and intermediate snapshots in larger projects.

For OpenRouter, `scope` limits **which changes can be accepted**, not which files the executor can read. Without `read_scope`, the snapshot includes all eligible files. With `read_scope: []`, it includes only paths in `scope`. A nonempty `read_scope` includes the union of both lists, subject to the same exclusions. The sandbox restricts filesystem and network access for commands; the prompt also forbids recursive invocations. Changes outside the allowed paths are not applied.

The project-root lock serializes script writes; `status` reads without taking it. This lock does not keep a built-in subagent out of the project while it works. Two runs may have different snapshots of one project. If the original state changes, the orchestrator stops rather than accepting a stale copy. It compares SHA-256 hashes and file modes and retains earlier copies when requesting fixes.

On Windows 11 with CLI 0.179.0-alpha.5.1, checks covered a local Responses server, command execution, filtering a dummy key, passing effort, and transferring a file after acceptance. These checks did not cover live OpenRouter generations, every compiler, a separate account, or every platform. [Verification details](openrouter.md)

## Historical checks of the original 0.1.0 skill

On December 11, 2026, 20 simulated command-parsing cases were checked on the original installation using Codex Desktop 26.1209.2433.0 and Codex CLI 0.177.0-alpha.2.1. In a separate new session, a plain-text invocation without a path loaded the instructions via `AGENTS.md`, the skill, and its registry. Text without the command stayed in normal mode. In eight read-only checks with `high` reasoning, the ID and effort in the client's child-session metadata matched the request. These results apply to the client and account on the date tested. Server telemetry and the skill selector were not independently checked.

Compare requested settings with session metadata when the client provides it. A successful launch or the agent's self-report describes execution, but does not confirm the actual model. [Skills documentation](https://learn.chatgpt.com/docs/build-skills) · [How AGENTS.md is loaded](https://learn.chatgpt.com/docs/agent-configuration/agents-md)

## Standalone installation check

In a clean temporary project, the Codex server's `skills/list` discovered `orchestrator` by name. `codex debug prompt-input` confirmed that the installed `AGENTS.md` rule and a plain-text invocation were present without attaching the skill. Neither check called a model.

In an authorized trial, the Codex CLI recorded one `spawn_agent` event. Both agents encountered the Windows error `registered Core process has no package identity` before their read commands ran. The full acceptance cycle and effective executor settings could not be verified in that session. The fallback rule was subsequently clarified: if the skill file is unavailable, delegation must stop.
