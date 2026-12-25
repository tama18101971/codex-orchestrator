# Changelog

[Русская версия](docs/ru/CHANGELOG.md)

## 0.14.0

- Check OpenRouter account balance via `GET /api/v1/credits` (`total_credits - total_usage`) alongside `GET /api/v1/key` (`limit_remaining` and `effective_budget.remaining_usd`) concurrently within `observation_timeout` (12 s). Remaining funds equal the minimum of known non-`null` values; `null` means no limit, and negative values trigger a pause.
- Enable the budget guard **by default** for paid `provider=openrouter` tasks (including previously saved paid runs without `budget` in `state.json`, without mutating legacy plans) with a `0.50` USD reserve and `60`-second poll interval. `budget_interval` no longer requires `reserve_usd` on paid OpenRouter models. `:free` models run without a guard unless `reserve_usd` is specified (`budget_interval` without `reserve_usd` on `:free` returns `reserve_required`); `provider=openai` is unchanged.
- Read `OPENROUTER_MANAGEMENT_KEY` (recommended session-only, never `setx`) strictly for `GET /api/v1/credits`, falling back to `OPENROUTER_API_KEY` when unset (a personal key owned by the account owner or org admin may not need a separate management key). On `401`/`403`, emit one explicit warning (`management_key_missing` or `management_key_rejected`), stop querying `/credits` for that run (rechecked on explicit `resume`), and pause with `no_key_limit` if the key itself has no spend limit (even when `effective_budget` exists). If the key has no limit and account credits are available, the guard runs using account balance (and `effective_budget`). Transient `/credits` errors (`429`, `5xx`, network, timeout) follow the same policy as `/key`.
- Inspect `error.metadata.limit_source` on `402`/`403` inside the loopback relay without logging bodies and forward status/body unchanged to the CLI: `openrouter_credits` (with dedicated `weight_exceeds_budget` guidance), `openrouter_key_limit`, `openrouter_guardrail_budget`, and `openrouter_workspace_budget` trigger `paused_budget`; `openrouter_in_flight_budget` retries up to 3 times honoring `Retry-After` (default `5` s, max `60` s, bounded by `deadline`, interruptible on pause/stop) and terminates as `interrupted` with `openrouter_in_flight_budget` when exhausted. `403` without/unknown `limit_source` passes through without pausing; `402` without a known `limit_source` keeps `provider_payment_required`.
- Isolate `OPENROUTER_MANAGEMENT_KEY` from all child process environments (`isolated_env`, `worker_config`, `_kill_process_tree`, `_validate_powershell_command`, `run_sandbox_command`, `run_probe`, `process`, and `workspace.git_env`), logs, state files, reports, CLI arguments, and secret checks (ignoring unset/empty keys in `contains_secret`/`redact_secrets`).
- Always overwrite `source`, `limit_source`, `error_reason`, `message`, and `credits_warning` in `pause_for_budget()` across consecutive pauses. Include `budget` in `planbundle` `route` and `execution_sha256` (older approvals require a fresh `bundle-preview` and approval; pre-change paid OpenRouter bundles re-import idempotently with default reserve). `$openrouter-key-balance` continues to check only the API key limit (`GET /api/v1/key`).
- Added `tests/test_budget_credits.py` (including `.github/workflows/test.yml`).

## 0.13.0

- Preserve the executor's working copy when `WORKER-CHECKLIST.md` is corrupted, missing, unreadable, or replaced by a directory. Restore checkmarks from `last_checklist()`, record the `invalid_checklist` issue, and move the stage to `blocked` so `diff`, `fix`, `review`, and `verify` stay available. `secret_in_workspace` and symlink checks remain enforced.
- Always route OpenRouter CLI requests through the local loopback relay so the CLI receives only an ephemeral token and never the real `OPENROUTER_API_KEY`, even without `endpoint` or a budget guard. Default routing, retries, timeouts, and relay metrics are preserved.
- Added `host-check ID --run` to execute only approved `host_commands` inside `codex sandbox` with network disabled, no `OPENROUTER_API_KEY`, and a disposable copy of `work`, recording actual exit code, elapsed time, bounded sanitized output tail (`host-check-<id>-<n>.log`, max 16 KiB, decoded line-by-line as UTF-8 with OEM fallback such as `cp866`), and stateful test/warning counters (`unittest`, `pytest`, `cargo test`, `node --test`). Timeout kills the full process tree; missing `codex` returns `codex_binary_required` and unavailable isolation returns `sandbox_unavailable`. Failed sandbox attempts (including `host_command_required`) are saved in `host_log` so a consented fallback keeps both attempts with `retry_reason` without marking cross-environment or `sandbox_error` retries `flaky`.
- Detect new or modified excluded files written in the executor sandbox (`report.ignored_writes`, folded by cache/artifact/tool directories and capped at 50 entries with `ignored_writes_total` and `ignored_writes_truncated`). Caches (`CACHES`, including `__pycache__`), artifact/dependency directories (`ARTIFACT_DIRS`: `.pio`, `node_modules`, `.venv`, `target`), and `.git`/`.agents`/`.codex` do not block; symlinks/junctions inside excluded paths are never opened or copied. Non-cache, non-artifact excluded files in `scope` (excluding non-`PRIVATE` files ignored by the source project's `.gitignore`, while `PRIVATE` patterns always block) block with `excluded_write`, check for `OPENROUTER_API_KEY`, save under `excluded-<attempt>/`, and never transfer to the project.
- In Git projects, filter new files (absent from `base`) ignored by the source project's rules via `git -C <root> check-ignore -z --stdin` consistently across `review`, `accept`, `diff`, `digest`, `verify_pause`, and `refresh-base`, reporting them in `changes.ignored_artifacts` without counting or transferring them. Symlink-crossing paths are skipped beforehand, and executor edits to `.gitignore` do not affect filtering; v0.12.0 states without `ignored_artifacts` remain compatible.
- Allow `refresh-base` in `review` as well as `awaiting_verify`: archives prior reviews/logs (`previous_reviews`, `past_host_logs`), clears `local_verification` and `verify_report`, transitions `review` back to `awaiting_verify` when required checks exist while keeping `review` on stages without required checks, keeps overlap blocked (`base_refresh_overlap`), and ignores Git-ignored artifacts.
- Added an `accept-tx.json` transaction journal for `accept` modeled on `plan-update.json` (single-stage, multi-stage, and native multi-stage runs). Repeating `accept ID` finishes interrupted runs safely; once `state.json` already equals `new_state`, recovery skips file checks and only finishes the plan and removes `accept-tx.json`. When `state.json` still equals `old_state`, `status` exposes `accept_pending: true` and `accept_transaction`, other mutating actions fail with `accept_pending`, and file conflicts stop recovery with `project_changed` listing `conflicting_paths` and hinting both `accept ID` and `accept ID --abort`.
- Record lock owner metadata (`pid` and UTC `started_at`) in `.codex-orchestrator/lock.json` outside `.codex-orchestrator.lock/` so installers can continue using `rmdir`; `project_busy` returns owner details without ever auto-removing locks, and lock cleanup retries transient Windows sharing violations on `lock.json`.
- Expanded `provider.verification_commands` to recognize `*-gcc` and `*-g++` (including `riscv-wch-elf-gcc` and `riscv-none-embed-gcc`), `ninja`, `go build`, `go test`, `cargo check`, `mvn test` / `mvn -V test` (and `mvnw`), and `npm`/`pnpm`/`yarn run test`. Removed `-V` from common info flags so `ctest -V` (`--verbose`) and `mvn -V test` (`--show-version`) confirm tests while `-V` still marks version-only invocations on `pytest` and `cargo`, alongside `clean`/dry-run/help/info commands (`make clean`, `make -n/-q/-v/-t`, `ninja -n/-t/clean`, `--version`, `--help`, `-h`, `--dry-run`, `gcc -v/-dumpversion/-E`, `cargo check --dry-run`, `cargo test --list/--no-run`, `go build -n`, `go test -list/-c`, `cmake --build --target clean`, `pio run -t clean`, `mvn -v`, `mvn test -DskipTests`). Compound commands still return `combined_command`.
- Added native `provider=openai` baseline scope tracking (`native-base.json` saved on first `run` of stage and preserved across `fix`/retry; legacy runs compatible), `outside_scope` blocking at `report` without revert (excluding caches, tool/artifact dirs, and Git-ignored artifacts), `self_reported: true` + `verification` on unconfirmed non-skipped `build`/`tests`, and `acknowledge-outside ID` (accepting matching `paths`, plus `paths: []` when user-reverted so exhausted fix budgets do not deadlock).
- Split `.agents/skills/orchestrator/SKILL.md` into the lean core + `openai` skill prompt (`~15.5 KB`) and four on-demand guides under `references/` (`openrouter.md`, `host-checks.md`, `recovery.md`, `planbundle.md`), keeping pre-action safety and consent gates inline. Updated `install.sh`, `install.ps1`, uninstallers, `tests/build_install_prompt.py`, and manifest format `codex-orchestrator/6` (17 managed files) with upgrades from `codex-orchestrator/1`–`/5` and user-file preservation.
- Replaced deprecated `Path.is_reserved()` / `PureWindowsPath.is_reserved()` calls in `workspace.py` and `planbundle.py` with `os.path.isreserved()` where available plus a pure-Python Windows device-name fallback without deprecation warnings; added Python `3.11` and `3.13` alongside `3.12` to `.github/workflows/test.yml`.

### Behavior changes

- **Unsandboxed host execution consent:** Manual `host-check` `start` events and manual `verify` `checks` without a passing sandboxed `host-check --run` record for OpenRouter now require explicit user consent passed as `unsandboxed: true` (otherwise rejected with `host_check_consent_required`) and are recorded as `self_reported: true` and `unsandboxed: true`. Retrying manually after a failed sandbox check requires `retry_reason`.
- **`host-check --run` restrictions:** Executes only approved entries from `host_commands` for the required check ID inside `codex sandbox` (no network, no `OPENROUTER_API_KEY`, disposable copy of `work`). On Windows, PowerShell's AST validator permits only assignments followed by a single pipeline and rejects compound chains, loops, `if`, and `try` (`unsupported_compound_powershell`). On Unix, commands run under `/bin/sh -e` with `pipefail` when supported. `environments` interpreters receive read-only access only; `--tool-dir` grants read-only access only to validated subdirectories (`bin`/`registry`/`git` for Cargo; `packages.lock`/`platforms.lock` exception + temp `PLATFORMIO_CORE_DIR` for PlatformIO; cycle/escape-checked copies for explicit `node_modules`).
- **New CLI actions & flags:** `host-check ID --run`, `accept ID --abort` (user-confirmed rollback returning `reverted_paths`, `already_base_paths`, and `conflicting_paths`), and `acknowledge-outside ID` (`{"paths": [...], "reason": "..."}`, including `paths: []` when outside-scope edits were reverted).
- **New error and issue codes:**
  - Sandbox & host verification errors: `host_check_consent_required`, `host_check_timeout`, `host_command_required`, `sandbox_unavailable`, `unsupported_compound_powershell`, `node_modules_link_cycle`, `unsafe_node_modules_link`, `git_ignore_failed`, `invalid_flag`.
  - Transaction recovery errors: `accept_pending`, `accept_transaction_changed`, `accept_already_committed`, `no_accept_transaction`.
  - Native scope & acknowledgement errors: `native_only`, `no_outside_scope`, `native_baseline_missing`, `native_baseline_changed`, `invalid_acknowledgement`, `outside_scope_mismatch`.
  - Non-fatal report issues moving a stage to `blocked`: `invalid_checklist`, `excluded_write`, and native `outside_scope`.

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
