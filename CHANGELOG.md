# Changelog

[Русская версия](docs/ru/CHANGELOG.md)

## Unreleased

- Preserve the executor's working copy when `WORKER-CHECKLIST.md` is corrupted, missing, unreadable, or replaced by a directory. Restore checkmarks from `last_checklist()`, record the `invalid_checklist` issue, and move the stage to `blocked` so `diff`, `fix`, `review`, and `verify` stay available. `secret_in_workspace` and symlink checks remain enforced.
- Always route OpenRouter CLI requests through the local loopback relay so the CLI receives only an ephemeral token and never the real `OPENROUTER_API_KEY`, even without `endpoint` or a budget guard. Default routing, retries, timeouts, and relay metrics are preserved.
- Added `host-check ID --run` to execute only approved `host_commands` inside `codex sandbox` with network disabled, no `OPENROUTER_API_KEY`, and a disposable copy of `work`, recording actual exit code (on Windows, PowerShell's AST validator allows only assignments followed by a single pipeline and rejects multi-command chains, loops, `if`, and `try` before launch with `unsupported_compound_powershell`, forwarding native exit codes verbatim and passing `2>&1` stderr-with-exit-0 while failing unhandled cmdlet errors; on Unix, `/bin/sh` uses `set -e` and enables `pipefail` when supported), elapsed time, bounded sanitized output tail (`host-check-<id>-<n>.log`, max 16 KiB, decoded line-by-line as UTF-8 with OEM fallback such as `cp866`), and stateful test/warning counters for `unittest`, `pytest`, `cargo test`, and `node --test`. Timeout kills the full process tree. Interpreters from `environments` receive read-only access only; explicit `--tool-dir` Cargo homes are detected reliably (even with only `bin/`) and expose only `bin`, `registry`, and `git` read-only (never root, credentials, or config); PlatformIO uses the existing `packages.lock`/`platforms.lock` write exception with a temporary `PLATFORMIO_CORE_DIR`; explicit `node_modules` directories copy internal directory links/junctions with cycle detection (`node_modules_link_cycle`) and reject escaping links (`unsafe_node_modules_link`). Missing `codex` on `PATH` returns `codex_binary_required` with setup guidance; unavailable isolation returns `sandbox_unavailable`. Failed sandbox attempts (including `host_command_required`) are recorded in `host_log` so a consented fallback preserves both attempts with `retry_reason` without marking cross-environment or `sandbox_error` retries `flaky`. Manual `host-check` `start` and unbacked `verify` checks for OpenRouter require `unsandboxed: true` (otherwise `host_check_consent_required`) and are marked `self_reported: true`.
- Detect new or modified excluded files written in the executor sandbox and list them in `report.ignored_writes` (folded by cache, artifact, and tool directories and capped at 50 entries, with `ignored_writes_total` and `ignored_writes_truncated` when truncated). Caches (`.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `__pycache__`), artifact/dependency directories (`.pio`, `node_modules`, `.venv`, `target`), and `.git`/`.agents`/`.codex` entries do not block the stage; symlinks and junctions inside excluded paths are never opened or copied (names only), while link checks on transferable files remain enforced. Non-cache, non-artifact excluded files inside `scope` (excluding non-private files ignored by the source project's `.gitignore`, while keeping `PRIVATE` patterns like `src/secrets_manager.c` always blocking) block the stage with `excluded_write`, are checked for `OPENROUTER_API_KEY`, are preserved separately under `excluded-<attempt>/`, and are never transferred to the project.
- In Git projects, filter new files (absent from `base`) ignored by the source project's rules via `git -C <root> check-ignore -z --stdin` consistently across `review`, `accept`, `diff`, `digest`, `verify_pause`, and `refresh-base`. Report them in `changes.ignored_artifacts` without counting them as changes or transferring them; newly created ignored artifacts after `review` do not invalidate `state.changes` (`paths`, `digest`, `added`, `removed`). Paths crossing symlinks (including `NotADirectoryError` when a file replaces a directory) are skipped before calling `git check-ignore`. Executor edits to `.gitignore` do not affect filtering. Existing v0.12.0 `review`/`awaiting_verify`/`blocked` states created without `ignored_artifacts` remain accepted only when their exact unfiltered snapshot matches `state.changes`. Non-Git projects behave as before.
- Allow `refresh-base` in `review` as well as `awaiting_verify`. Refreshing in `review` archives the invalidated review (if verified or independently reviewed) in `previous_reviews`, archives `host_log` in `past_host_logs`, removes `local_verification` and `verify_report` from `state.report`, transitions `status` back to `awaiting_verify` when required checks exist (updating the Markdown plan via `update_plan` for multi-stage runs) while keeping `review` on stages without required checks, and requires rerunning required checks and `verify` before `accept`. Overlap with executor files remains blocked (`base_refresh_overlap`), and Git-ignored artifacts do not cause `review_changed`.
- Added an `accept-tx.json` transaction journal for `accept` modeled on `plan-update.json`. It records state/plan hashes and `base`/`work` file fingerprints before transferring files, writing `state.json`, and updating the Markdown plan (covering both single-stage and multi-stage runs and native `openai` multi-stage runs). Interrupted accepts can be completed by repeating `accept` (including after crashes mid-transfer, after transfer before `state.json`, or after `state.json` before the plan — even on the final stage). Once `state.json` already equals `new_state`, recovery skips checking project files and only finishes the plan and removes `accept-tx.json` without overwriting post-accept edits. While `state.json` is still `old_state`, `status` observes with `accept_pending: true` and `accept_transaction`, other mutating actions return `accept_pending`, and conflicting files stop recovery with `project_changed` listing `conflicting_paths` and hinting both `accept ID` and `accept ID --abort`. Explicit `accept ID --abort` (only on user request) reverts only files still equal to `work` back to `base`, preserves foreign edits, marks `aborting: true` so interrupted rollbacks finish on repeat, removes `accept-tx.json`, keeps the stage in `review`, and returns `reverted_paths`, `already_base_paths`, and `conflicting_paths` (refusing with `accept_already_committed` once `state.json` equals `new_state`).
- Record lock owner metadata (`pid` and UTC `started_at`) in `.codex-orchestrator/lock.json` rather than inside `.codex-orchestrator.lock/` so installers can continue removing the empty lock directory with `rmdir`. `project_busy` includes these owner details when available. Locks are never automatically removed, including when the recorded PID appears dead or `lock.json` is missing or unreadable.
- Expanded `provider.verification_commands` to recognize cross-compilers matching `*-gcc` and `*-g++` (including `riscv-wch-elf-gcc` and `riscv-none-embed-gcc`), `ninja`, `go build`, `go test`, `cargo check`, and `npm`/`pnpm`/`yarn run test`. Non-building and info-only invocations (such as `make clean`/`distclean`/`mrproper`/`help`, `make -n`/`-q`/`-v`/`-t`, `ninja -n`/`-t`/`clean`, `--version`, `--help`, `-h`, `-V`, `--dry-run`, `gcc -v`/`-dumpversion`/`-E`, `cargo check --dry-run`, `cargo test --list`/`--no-run`, `go build -n`, `go test -list`/`-c`, `cmake --build --target clean`, and `pio run -t clean`) are no longer treated as confirmation. Compound commands still return `combined_command` and do not confirm results.
- Added baseline scope checking and `self_reported` verification marking for native `provider=openai` runs. The first `run` of a stage saves `.codex-orchestrator/runs/<id>/<stage>/native-base.json` (excluding caches, tool/artifact directories, and Git-ignored artifacts) and preserves it across `fix` and retry runs. At `report`, changes outside `scope` (or any eligible change when `readonly: true`) block the stage with issue `outside_scope` and the file list without reverting anything; unconfirmed non-skipped `build`/`tests` claims are marked with `self_reported: true` and `verification` (`"self_reported"`). Added `acknowledge-outside ID` (`{"paths": [...], "reason": "..."}`) to explicitly confirm user-made edits by recording their current fingerprints, clearing `outside_scope` (returning to `review` if no other issues remain, or leaving remaining issues in `blocked`), and re-triggering if those paths change again. Existing native runs started without a baseline remain compatible.

## 0.12.0

- Plan software, website and graphics projects with `$project-planner`. Interviews and revisions stay in the repository. PlanBundle v1 separates approval of a revision from preview, import and execution. If the runner cannot enforce a required acceptance check, it refuses the handoff.
- Check an OpenRouter key’s USD spending cap and remaining allowance with `$openrouter-key-balance`, without calling a model. This is not the account balance.
- Set an optional reserve for a paid OpenRouter run. At the reserve, or if the allowance cannot be verified, the orchestrator pauses before admitting new paid requests. In-flight requests can still incur charges. Use `$orchestrator status` or `$orchestrator resume` in the same repository without copying a run ID.
- Both installers now manage all three project skills and upgrade earlier managed installations. The English and Russian standalone installation prompts contain the same offline package. The OpenRouter loopback relay no longer waits for reverse DNS on startup.

## 0.11.1

- Orchestrator instructions, CLI help, built-in messages, and new plans use English. Chat replies follow the conversation language. Command syntax is unchanged, and existing Russian plans remain resumable.
- Added complete English and Russian documentation, including the standalone installation prompts.

- If renaming a fully copied snapshot is denied, the orchestrator continues with that snapshot and reports its path and OS error code. Review recovers older interrupted read-only snapshots only after checking them against the baseline.

## 0.11.0

- Added the local `refresh-base` command for stages in `awaiting_verify`. It refreshes the baseline and working copy after separate project changes, preserves the executor's diff, and archives verification results for the previous digest.

## 0.10.1

- Preserved the `invalid_progress` code and safe diagnostics with the checklist entries.
- `host-check` retains partial counters for a single run and the failed check result when test collection reconciliation fails. A successful run's metadata can be corrected without rerunning the tests.

## 0.10.0

- Added an initial preflight snapshot, note-age checks, time reminders, and a `partial` report for unfinished assignments.
- The relay distinguishes request start, HTTP response, stream completion, and interruption. It records the failure phase, partial provider confirmations, and command retry statistics.
- Verification commands can be fixed in advance via `host_commands` and `plan-checks`. For multi-process runs, individual results and collection size are reconciled.
- `verify` saves a separate report with check history. `accept` validates that report and returns its reference and the paths applied.

## 0.9.0

- Added the `awaiting_verify` status, a per-stage attempt number, and host-check progress.
- `host-check` and `verify` retain the history of failed runs and retries, native failures, and warning comparisons between stages.
- Documented how to diagnose test failures that depend on execution order or shared state.

## 0.8.0

- OpenRouter fixes have separate F items and structured host feedback. The report identifies the attempt in which the text last changed.
- Added checks for pytest-qt registration and plugin autoload, expanded PowerShell argument parsing, and improved counting of command failure causes.

## 0.7.0

- During an OpenRouter run, `status` shows `running` and reads progress without taking the lock. It checks whether the control process is present.
- Progress includes the phase, CLI and provider event times, cumulative metrics, and a separate note modification time. The attempt result is saved on exit.
- Instructions for new plans break stages into small checklist items.

## 0.6.1

- On Windows, the OpenRouter control process runs on the host with client authorization. Executor commands remain in MXC without network access.
- `run` checks MXC before creating an attempt. `probe` tests the same profile without a key or generation.
- Diagnostics distinguish HRESULT `0x800706D9`, service unavailability, and timeouts. A failed probe preserves plan state and the previous copy.

## 0.6.0

- OpenRouter saves an intermediate report and a checklist for every attempt, including timeouts.
- The plan sets environments and required host checks. `status` shows `pending_verify`; `accept` checks for `verify` results for the snapshot.
- Added request and command timing, safe CLI diagnostics, and check handoff when MSYS fails.
- On Windows the executor receives `apply_patch.cmd` for multiline UTF-8 edits.

## 0.5.0

- Added the local `verify ID` step for OpenRouter stages in `blocked` or `review`. Commands, exit codes, and short results are bound to the snapshot and saved in the stage report alongside the original executor report in the acceptance history.
- If tests or builds are unavailable in isolation, the skill verifies the completed snapshot on the host and performs acceptance without calling OpenRouter again or using up a fix attempt.

## 0.4.0

- When resuming an OpenRouter plan, `endpoint` can be specified or changed alone or with `iterations`. Without it, the existing route is preserved.
- Before saving, the script checks the tag against the plan's model and reasoning level. If the check fails, both parameters remain unchanged. Accepted stages, snapshots, and the fix counter are preserved.

## 0.3.1

- Fixed parsing of PowerShell commands in which Codex CLI combines single and double quotes. Individual pytest runs retain their exit codes, including when using an explicit `exit $LASTEXITCODE`.
- When a result is unconfirmed, the report and log explain why. For compound commands, the overall exit code is stored separately from individual check results.
- The default run limit is now one hour. On timeout, the log keeps available results from completed commands. An interrupted stage requires review.
- The running script's version is available via `--version`, `status ID`, and executor metrics.

## 0.3.0

- Added an OpenRouter `endpoint` parameter, model-tag validation, and routing for all CLI requests without provider fallback.
- The route is stored in the plan, run state, and statistics. Existing plans without an endpoint continue to work.
- Included fixes for recognizing pytest in PowerShell and tracking individual verification commands.

## 0.2.3

- Reports list blocking reasons and missing task numbers. The `done` example accounts for stage length.
- Added local `review ID --independent` for `blocked` stages. It preserves the original executor report and independent check results.
- `resume ID` can change `iterations` without resetting fixes already used.
- Network errors from the catalog and CLI include a safe description of the cause. Updated the built-in model registry and added `astra-6.3`.

## 0.2.2

- Added local `review` and targeted `fix` for interrupted OpenRouter assignments, including older snapshots.
- Progress is available on stderr and in `progress.json`. Skill instructions keep waiting inside the tool invocation.
- Snapshots exclude pytest, Ruff, and mypy caches. `outside_scope` errors list the paths involved.
- `read_scope` limits the files included in a copy. The log stores catalog data separately.

## 0.2.1

- A single JSON report can be surrounded by text. Unconfirmed checks and an empty diff when edits are expected block acceptance.
- Added an OpenRouter key usage counter, HTTP 429 retry-time checks, and command diagnostics.
- Fixed access to Python and local PlatformIO on Windows. Added a CH32V003 check inside the isolated CLI.

## 0.2.0

- Added `openai` and `openrouter` provider selection, dynamic effort and model validation, and isolated Codex CLI execution.
- Grouped tasks into checkpoints; added resumption of Markdown plans, review, and application of changes.
- Added local statistics, reproducible comparisons between modes, and CLI tests with a local server.
- Added upgrade from the original manifest format and a new standalone package.

## 0.1.0: Initial release

- Extracted a local skill with one built-in subagent, live model and reasoning checks, independent acceptance, and Git controls.
- Added PowerShell, Bash, and single-prompt installers; a managed `AGENTS.md` rule; backups; and manifest-based removal.
- Added documentation and automated installer lifecycle checks.
