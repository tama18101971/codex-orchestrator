# OpenRouter executor protocol

Read this guide **before** running `check`, `init`, `probe`, `plan-checks`, or `run` with `provider=openrouter` (including `plan=` continuations for OpenRouter runs).

## Safety and consent before acting

- Require an exact model ID from the OpenRouter API; never use OpenAI aliases. Explicit model selection authorizes its use for this task, including fixes. Do not ask about pricing unless unexpected cost terms arise.
- Never silently replace the model or provider, remove `:free`, switch or drop `endpoint` after an error or during a fix, change cost terms or data sharing, or launch a comparison experiment without a separate user request.
- Never read, print, or log `OPENROUTER_API_KEY` or `OPENROUTER_MANAGEMENT_KEY`, and never change user settings or authentication. Use only the isolated CLI via `orchestrator.py`. Never launch an external model without the required isolation. `OPENROUTER_MANAGEMENT_KEY` is used only for `GET /api/v1/credits` and must never enter the Codex CLI, executor sandbox, logs, state files, command arguments, or Git.
- The external provider sees files read by the executor and command output. Before running OpenRouter, inspect the project for nonstandard secrets and respect project restrictions on data sharing. If the task allows reading only part of the repository, do not send the rest (`read_scope`).

## Model, endpoint, and budget guard

Run `check` before `init`: `{"model":"exact ID","effort":"high"}` (plus `"endpoint":"vendor/tag"` when supplied) checks the catalog without generation. Because the Codex sandbox has no network access, run `check` and any other controller command that contacts OpenRouter (`usage`, `resume` with `endpoint`, `run`) on the host with the client's normal permission on the first attempt rather than trying inside the sandbox first. Verify the skill scripts' source beforehand. Permission covers only the controller; executor commands remain in MXC under the `worker` profile with network disabled—do not run executor commands on the host, change services, or disable the sandbox, and stop if permission is denied. If `effort` is omitted, leave it out. If unsupported, report the valid choices from `detail` instead of substituting one.

For paid `provider=openrouter` tasks (including previously saved paid runs without a stored `budget`), the budget guard is active by default with a `0.50` USD reserve and a `60`-second poll interval. Pass `reserve_usd=1.00` to override the default, and `budget_interval=60` (whole seconds `1`–`3600`, default `60`) to adjust polling; `budget_interval` does not require `reserve_usd` on paid models. `:free` models run without a guard unless `reserve_usd` is explicitly set (zero price is verified via the catalog; `budget_interval` without `reserve_usd` on `:free` returns `reserve_required`). `provider=openai` is unchanged (`reserve_usd` / `budget_interval` return `budget_requires_openrouter`). Forward explicit options in the original command to `init`. Never read or log either key yourself.

The guard computes remaining funds as the minimum of known non-`null` values among:
- account balance (`total_credits - total_usage`) from `GET /api/v1/credits` (using `OPENROUTER_MANAGEMENT_KEY` when set, otherwise falling back to `OPENROUTER_API_KEY`; a personal key belonging to the account owner or org admin may not need a separate management key);
- per-key `limit_remaining` from `GET /api/v1/key`;
- `effective_budget.remaining_usd` from `GET /api/v1/key` (guardrail/workspace/key budgets).

`null` means no limit (not `0`); negative values trigger a pause. If `OPENROUTER_MANAGEMENT_KEY` is not set or `/api/v1/credits` returns `401`/`403`, the controller emits one explicit warning (`management_key_missing` or `management_key_rejected`), stops querying `/credits` for that run (rechecked on explicit `resume`), and:
- if the key has a spend limit, continues using the key limit and `effective_budget`;
- if the key has no spend limit (`limit` / `limit_remaining` = `null`), pauses with `no_key_limit` even when `effective_budget` is present (set an account-level `OPENROUTER_MANAGEMENT_KEY` or configure a key spend limit).

Recommend setting `OPENROUTER_MANAGEMENT_KEY` for a single session only (not `setx` or a persistent user environment variable), because persistent user variables can be read by other processes running as that user.

Network errors, `429`, and `5xx` on `/credits` follow the same policy as `/key` (one retry on active checks/POST, pause otherwise; unknown values are treated as neither `0` nor infinity). During execution, the loopback relay also checks `error.metadata.limit_source` on `402`/`403`: `openrouter_credits` (with dedicated guidance for `weight_exceeds_budget`), `openrouter_key_limit`, `openrouter_guardrail_budget`, and `openrouter_workspace_budget` trigger `paused_budget`; `openrouter_in_flight_budget` retries in the relay up to 3 times honoring `Retry-After` (default `5` s, max `60` s, bounded by `deadline`) and finishes the stage with `openrouter_in_flight_budget` (not `paused_budget`) if exhausted. `403` without or with an unknown `limit_source` passes through without pausing; `402` without a known `limit_source` keeps `provider_payment_required`.

When the observed remaining amount is at or below the reserve, unavailable, or a pausing `402`/`403` occurs, do not start fresh paid work. Let the controller preserve the active attempt and stop it within the bounded grace period. Explain the pausing source, amount, accepted progress, unaccepted work, and the next literal command, `$orchestrator resume`, in the language of the conversation. Work in progress and delayed accounting can still cost money; a reserve is not an enforced ceiling or a reservation for this project.

Only OpenRouter supports the optional `endpoint`, an exact tag from the model catalog. Example: `$orchestrator provider=openrouter model=z-ai/glm-5.3-flash endpoint=crusoe/fp4 effort=low -- Inspect README.md`. Pass the endpoint both to `check` and in the original `init` command. Announce it before launch and include it in the report. New tasks without an endpoint use default OpenRouter routing. On continuation without an endpoint, keep the route in status. Change it only on an explicit user request via `resume`. On `endpoint_unavailable`, show the options in `detail` and stop. Confirm the provider using `metrics.confirmed_provider` where available. For incomplete observations, show `confirmation_coverage` and separately report `responses_interrupted`. Check `relay_error` and `cli_diagnostic` separately. Catalog data only describe the requested route.

For paid work, compare usage counters before the task and after the counter updates (`usage` or `metrics.key_usage_*`). Do not present total key spending as the exact cost of a single call.

## Copy isolation and host verification setup

At `init`, set `read_scope` on the stage or at the top level to copy only `scope` plus additional `read_scope` paths, for example:

```json
{"command":"$orchestrator provider=openrouter model=vendor/model effort=high -- Add UART support","task_type":"implementation","stages":[{"tasks":["Inspect the existing UART implementation. Implement a buffer in src/.","Build with pio run and fix errors."],"scope":["src/"],"read_scope":["inc/"],"environments":{"K":"C:/core/Scripts/python.exe","G":"C:/gui/Scripts/python.exe"},"required_checks":{"K.lint":"other","K.full":"tests","G.target":"tests","G.full":"tests"},"host_commands":{"K.lint":"python -m ruff check .","K.full":"python -m pytest -q","G.target":"python -m pytest -q tests/test_gui.py","G.full":"python -m pytest -q"}},{"tasks":["Add an overflow test in test/. Run it."],"scope":["test/"]}]}
```

An empty `read_scope` copies only `scope`; omitting it copies the whole eligible project. Use empty `scope` for stages requiring no edits (`readonly=true` for strict read-only; nonempty `scope` means a diff is expected). Only scope grants write access. Git, `AGENTS.md`, and `.venv` are excluded. Include applicable project rules in `tasks`, check dependency availability, and perform Git checks yourself.

At `init` for OpenRouter, give each required host check a separate stage key in `required_checks` and mapped paths in `environments`. Before a paid run, verify the host paths and required dependencies, including Qt. The script checks access against explicitly provided directories and reports limitations to the executor. Run host commands yourself; do not substitute global Python for `K`/`G`. For an older plan with `K`/`G` in the text, verify all commands in the corresponding group.

For every `required_checks` key, set its exact command under the same key in `host_commands` (e.g. `{"G.full":"python -m pytest -q"}`). On older plans without commands, pass this dictionary directly to `plan-checks ID` while the stage is `ready` and has not started. Verify `check_plan` in `status` before launch. Do not include secrets or private paths. Commands remain on the host; `init`/`plan-checks` do not execute them. Keep host checks in `required_checks` and use the same command in `start` and `verify`. If a fixed suite must be split across processes, list every actual invocation separately (see [host-checks.md](host-checks.md)).

On Windows with PlatformIO installed, find the SDK root from `pio.exe` in `penv/Scripts` and pass `run ID --tool-dir <SDK root>`. Verify the SDK location and contents beforehand. Use `pio run -e <environment>` and check the artifact. On `windows_executable_incompatible`, report the incompatible tool; do not repeat the same run or weaken isolation.

## Windows and MXC

On Windows for OpenRouter, launch the controller's `run ID`—as well as `check` and any other controller command that contacts OpenRouter (`usage`, `resume` with `endpoint`)—on the host with the client's normal permission on the first attempt, since the Codex sandbox has no network access and nested MXC must be avoided. First verify the skill scripts' source and paths to Python and `codex.exe`. Permission covers only the controller; executor commands remain in MXC under the `worker` profile with network disabled. Do not run executor commands directly on the host, change Windows services, or disable the sandbox. Stop if permission is denied.

Before creating an attempt, every OpenRouter `run` probes MXC using a local command without a key. For separate diagnosis, use `probe ID` with the same `--tool-dir` settings (`probe` is also available before `init` without an ID). With `detail.source=mxc_probe`, no executor started. For `mxc_0x800706d9` (`0x800706D9`), check for a nested sandbox. `mxc_provisioning_unavailable` means the provisioning service is unavailable. With `mxc_service_unavailable`, the CLI could not open the service. If a nested probe failed, test `probe ID` on the host with client permission. Continue the original run with the same ID only after the probe succeeds. If the host probe fails, report the cause and stop. Failures after the CLI starts use [recovery.md](recovery.md).

## Running and waiting

Run `run ID --quiet-progress` and wait for completion inside the tool without intermediate model calls. Tell the user the path `.codex-orchestrator/runs/ID/NUMBER/progress.json` (`NUMBER` = `stage + 1`). The script updates it every 30 seconds. Do not poll the file, status, or directory, and do not generate waiting messages. On user request, read `status ID` without stopping the run. Check `attempt`, `progress.phase`, `last_cli_event_at`, `last_response_at`, and `summary_updated_at`; `updated_at` indicates a snapshot write. Report `interim_report.done` separately. Phase `provider` means an open request; `command` means a local command is running. Lack of events alone does not establish a hang. `idle_files_s` measures time since any file (including the checklist) changed; pauses during reading and tests are normal.

When `functions.exec` and `tools.exec_command` are available, use a single cell with `yield_time_ms` longer than the run timeout, allowing time for setup and saving. This Windows example assumes the default one-hour timeout; replace `ID` with the verified hexadecimal ID. On other operating systems omit `sandbox_permissions` and `justification`.

```js
// @exec: {"yield_time_ms": 3900000}
let r = await tools.exec_command({cmd: "python -I -B .agents/skills/orchestrator/scripts/orchestrator.py run ID --quiet-progress",
  sandbox_permissions: "require_escalated",
  justification: "Allow the controller to run on the host for stage ID with executor commands isolated in MXC?",
  yield_time_ms: 30000})
let output = r.output
while (r.session_id != null) {
    r = await tools.write_stdin({session_id: r.session_id, chars: "", yield_time_ms: 300000})
    output += r.output
}
text(output)
```

If the environment returns `cell_id`, wait for that cell with `functions.wait` and a long wait. In other clients, use a completion notification or the longest blocking wait on the same session.

Check `remaining_s` and `summary_age_s` in `progress`. `checkpoint_overdue` means no first attempt note yet; `checkpoint_stale` means the note has not been updated recently; `checkpoint_invalid` means it could not be read safely. `possible_command_loop` signals repeated commands; check activity without launching a duplicate. With `partial_work`, inspect the saved copy and next step in `executor_report`, and use [recovery.md](recovery.md) / a targeted `fix` within the correction budget.

For OpenRouter host verification (`plan-checks`, `pytest-plugins`, `host-check`, `verify`), read [host-checks.md](host-checks.md) before running checks. For interruptions, `blocked`, `controller_exited`, `refresh-base`, or `accept` recovery, read [recovery.md](recovery.md).

## Corrections and structured findings

For writable OpenRouter work, pass concise feedback to `fix ID` and a separate `findings` entry for each defect:

```json
{"feedback":"Fix the import and rerun the scenario.","findings":[{"id":"G.target","command":"python -m pytest -q tests/test_sync.py","exit_code":1,"path":"tests/test_sync.py","line":42,"summary":"NameError when creating UpdateOptions. Add the missing import."}]}
```

Use only observed check results. Remove secrets, private paths, source code, and raw logs before sending. Verify each `F` item against the diff and checks on the new snapshot. In `status`, report `fix_done` and `fix_total` separately from the original `T` items. When `summary_attempt` differs from `attempt`, identify the summary as inherited; if `summary_attempt` is empty, the originating attempt is unknown. Use `command_failures` in `metrics` to group failed commands and verify the cause from check results.
