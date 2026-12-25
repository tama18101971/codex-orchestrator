# Commands and resuming work

[Русская версия](ru/usage.md)

Start a new Codex session in the root of the project where the skill is installed. To invoke it, start your message with the separate token `$orchestrator`. Quoting the token, discussing the skill or asking to modify it does not start a run. Use the English command syntax regardless of the language of your request; the orchestrator replies in the language you use.

| Parameter | Rule |
| --- | --- |
| `provider` | `openai` (default) or `openrouter`. |
| `endpoint` | OpenRouter only. One exact [route tag](openrouter.md#choosing-an-endpoint) for the model. When resuming, specify a new tag or omit this parameter to keep the current route. |
| `model` | One positional model or `model=ID`. OpenRouter requires a full ID. |
| `effort` | For `openai`, defaults to `high` if supported. For `openrouter`, omit it to let the model service choose. Explicit levels are validated. |
| `iterations` | Number of additional correction attempts allowed after review **per stage**. Defaults to 3; 0 permits only the initial assignment. |
| `plan` | Defaults to `auto`. When resuming with `plan=<path>`, you may also supply `iterations` and, for OpenRouter, `endpoint`. |
| `reserve_usd` | Positive budget reserve in USD for OpenRouter. Defaults to `0.50` USD on paid models (including older saved runs without `budget`). `:free` models have no guard unless `reserve_usd` is set explicitly. |
| `budget_interval` | Active budget-check interval, 1–3600 whole seconds (default 60). Does not require `reserve_usd` on paid OpenRouter models; returns `reserve_required` on `:free` without `reserve_usd` and `budget_requires_openrouter` on `openai`. |
| `--` | Separates parameters from task text, especially when the first word contains `=`. |

## Status and resume without an ID

From a chat opened in the installed project's root, enter `$orchestrator status` to see task names, progress and the next action without contacting a provider. A bare `$orchestrator` never starts a task. Enter `$orchestrator resume` to continue a saved task in that same repository; no remembered ID or original chat is needed.

- One eligible run: continue that run after checking its state and saved work. A [budget pause](openrouter.md#automatic-budget-pause) also requires a fresh key limit and account balance check. Accepted stages are not rerun.
- Multiple candidates: choose by task name and progress. The most recent one is not selected automatically.
- Already running: show progress rather than starting a duplicate. No eligible run: report that fact without creating a task or searching neighboring repositories.

The corresponding controller commands are `python -I -B .agents/skills/orchestrator/scripts/orchestrator.py status` and `python -I -B .agents/skills/orchestrator/scripts/orchestrator.py resume`. The first is always read-only; the second is an explicit continuation that can authorize another billed attempt. If the controller returns `selection_required`, wait for the user to select a candidate. If the saved task is `paused_budget`, inspect its reason before resuming.

For example, after a pause the skill might say: “Checkout form is paused. Two of five stages are accepted. Stage three is saved but not accepted. Restore the key allowance, then enter `$orchestrator resume`.” In a Russian conversation the explanation is Russian; the commands are still `status` and `resume`. You can still select a run explicitly by ID via the controller or use the existing `plan=` path.

## Chat command syntax

For a new task, use `$orchestrator [parameters] -- task text`. To resume, use `$orchestrator plan=<path> [endpoint=<tag>] [iterations=<number>]`. Square brackets mark optional elements; do not type them.

- Write named parameters as `key=value`, with no spaces around `=`. Keys are lowercase and values must not be empty. The chat parser splits the prefix on whitespace; quotation marks are literal characters, not shell quoting.
- Named parameters can appear in any order. Specify the model once, either as `model=sol` or as a separate token such as `sol`. Before a model has been selected, the first token without `=` names the model. Once a model has been selected, the first such token starts the task text if `--` was omitted.
- Put a separate `--` before the task, especially if it starts with `name=value`. Everything after the separator belongs to the task, even words that look like parameters. Internal line breaks are preserved.
- The default provider applies to the executor. The primary model in the current session manages the plan and reviews the result.

```text
$orchestrator sol Explain the purpose of this project
$orchestrator effort=high model=sol -- timeout=30 appears in the configuration. Explain which component reads it.
$orchestrator model=luna iterations=0 -- Read only. Explain the project structure.
$orchestrator provider=openrouter model=deepseek/deepseek-v4.1-flash-1214 -- Add unit tests
$orchestrator provider=openrouter model=deepseek/deepseek-v4.1-flash-1214 endpoint=stepfun/fp8 effort=high iterations=4 -- Check the timer handling
```

## Choosing the executor, model and route

### `provider`, `model` and `effort`

With `openai` the executor is a native Codex subagent. Use an alias (case-insensitive) or a full ID. If you omit `effort`, the default is `high` when the selected model supports it. Check availability against the client's model list. If the list is unavailable, use the [native model registry snapshot](../.agents/skills/orchestrator/references/models.md).

For `openrouter`, supply the full catalog ID, including any variant suffix such as `:free`. The skill uses an isolated Codex CLI. If you omit `effort`, the server chooses. An explicit level must be supported by the model, and a pinned route must accept reasoning parameters. Request `none` only if the catalog allows it. On `unsupported_effort`, look in `detail` for alternatives. Availability of the example models and routes can change. See [OpenRouter models and effort](openrouter.md#models-and-effort).

### `endpoint`

Supply one exact route tag for the selected model. For example, `endpoint=stepfun/fp8` pins StepFun FP8 if the model's catalog lists that tag. A provider's base tag may cover several variants. Validation considers route status, tool support, reasoning and, for `:free`, zero input and output prices. If validation returns `endpoint_unavailable`, `detail` lists active tags. An active tag alone guarantees neither compatibility with every parameter nor access for your account. See [checking and confirming a route](openrouter.md#choosing-an-endpoint).

A new task without `endpoint` uses normal OpenRouter routing. When you pin a tag, requests for the stage and subsequent corrections use that route with provider fallback disabled. Resuming without this parameter preserves the current choice, including an unpinned route.

### `iterations` and `plan`

`iterations` sets the total number of **post-review corrections per stage**. The default is 3. Use a nonnegative integer written with ASCII digits `0–9`. At `iterations=0`, the executor may complete its original assignment and fix errors during that run, but there is no additional `fix` run after review. Network retries are counted separately. Acceptance resets the correction counter for the next stage.

Omitting `plan` or passing `plan=auto` starts normal planning for a new task. A short task needs only one stage. A multi-stage task gets a Markdown plan; pass its path to resume. Single-stage tasks have no Markdown plan. Use `$orchestrator status` to find them or select one explicitly by its controller ID.

## From task to acceptance

A short task runs as one stage. For multiple stages, `.codex-orchestrator/plans/<id>.md` records parameters, tasks such as T1 and T2, and checkpoints such as CP1 and CP2. Task numbering restarts at each stage. The executor completes the entire group, fixes build errors as it goes, then stops at the checkpoint. Fixes requested by the orchestrator after review are counted separately.

The temporary OpenRouter checklist is copied into the plan when control returns, including after a graceful cancellation. A native agent returns its checkmarks with its report. The plan reflects `.codex-orchestrator/runs/<id>/state.json`. To resume a multi-stage task you need both files; for OpenRouter, keep the generated snapshots as well. A single-stage task has no Markdown plan: use `$orchestrator resume` or the explicit controller ID. Do not edit the checkboxes by hand; a mismatch stops the run. The current stage index in JSON is zero-based.

```text
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md iterations=3
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md endpoint=stepfun/fp8
$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md endpoint=stepfun/fp8 iterations=4
```

Substitute the path returned when your plan was created. The executor keeps its model and effort. After interruption, file and task state is recovered; the previous OpenRouter process's context is not replayed. Finish any outstanding review before advancing.

The first command keeps the current limit. The second sets a total of three corrections per stage; if two have already been used, one remains. `status ID` shows `iterations` and `corrections`. To update the limit without starting an executor, pass `{"iterations":3}` on stdin to `resume ID`. You can use the plan path instead of the ID. The command updates the state and the Markdown plan. A limit below the number already used returns `below_corrections`.

The third command pins a route for the first time or replaces the saved tag, keeping the limit. The fourth sets both route and limit. Choose a tag from the catalog for the already-saved model. The script validates the tag together with the saved `effort`. The route takes effect on the next executor run, including a correction run. Accepted stages, working snapshots and current status are preserved. To go back to automatic routing from a pinned route, start a new task without `endpoint`. An empty value, `null` and a special `auto` mode are not supported for `endpoint`.

To change settings without starting an executor, pass JSON on stdin to `resume ID`. For example, in PowerShell:

```powershell
'{"endpoint":"stepfun/fp8","iterations":4}' | python -I -B .agents/skills/orchestrator/scripts/orchestrator.py resume 0123456789abcdef
```

If route or limit validation fails, neither setting changes. Check the result with `status ID`.

After updating settings, proceed according to the current status. For `ready`, you can start the next stage. For `delegated`, wait for the native subagent's report. For `running`, observe via `status ID`; do not start a second executor. For `review`, finish the review. For `awaiting_verify`, attest to the host checks with `verify ID` before `accept ID`. For `blocked` or `interrupted`, use the recovery procedures below. A completed plan returns `already_complete`. Supplying `endpoint` for an `openai` plan returns `endpoint_requires_openrouter`. Resume accepts the plan path, `iterations` and `endpoint`. Trying to pass a new `model`, `provider`, `effort` or task text returns `resume_only`.

## Controller script options

Chat commands pass parameters to the skill. For automation or diagnostics, run the controller script from the installed project's root. For actions that take data, pass arguments as UTF-8 JSON on stdin. Address a saved run by its 16-character lowercase hexadecimal ID or by the saved plan path, using forward slashes. In PowerShell, single-quote strings containing `$orchestrator` so the shell preserves the dollar sign.

```powershell
$script = '.agents/skills/orchestrator/scripts/orchestrator.py'
python -I -B $script --version
'{"command":"$orchestrator plan=.codex-orchestrator/plans/0123456789abcdef.md endpoint=stepfun/fp8 iterations=4"}' | python -I -B $script parse
'{"model":"deepseek/deepseek-v4.1-flash-1214","endpoint":"stepfun/fp8","effort":"high"}' | python -I -B $script check
python -I -B $script status 0123456789abcdef
```

`parse` checks syntax offline and returns the parsed parameters. Parsing a resume command does not read the plan file. `check` checks the OpenRouter catalog without invoking a model. Pass `model` in JSON and, if needed, `endpoint` and `effort`. Replace the sample ID with the real run ID for actions on existing runs. `status` is read-only. `resume ID` with explicit configuration on stdin updates settings without executing; `resume` or `resume ID` without options can continue one eligible attempt. Do not follow a successful dispatch with an immediate duplicate `run`.

| Script flag | When to use it |
| --- | --- |
| `--timeout <seconds>` | Positive integer; defaults to 3600. Limits the current OpenRouter run, including catalog checks and time spent waiting for network retries. Not saved in the plan. |
| `--quiet-progress` | Suppresses periodic OpenRouter progress messages on stderr. Progress still goes to `progress.json` and stdout still returns the final JSON. |
| `--tool-dir <directory>` | Repeat this flag to grant the OpenRouter executor access to installed tools. The path must be an existing directory, not the home directory, project root or drive root. Use your shell's quoting for paths with spaces. |
| `--independent` | Used only with `review` for independent review of a blocked OpenRouter stage. Requires a report on stdin. |
| `--abort` | Used only with `accept` to roll back an interrupted `accept-tx.json` transaction. Run only on explicit user request. |
| `--version`, `--help` | Show the installed script version and interface help, respectively. |

```powershell
python -I -B $script run 0123456789abcdef --timeout 1800 --quiet-progress --tool-dir 'C:/SDK/PlatformIO' --tool-dir 'C:/Tools/compiler/bin'
```

`run` actually starts the current OpenRouter stage. Pass `--timeout` and `--tool-dir` again when needed. Replace the example SDK paths with directories on your machine. See [OpenRouter tooling and isolation](openrouter.md#what-runs-without-an-endpoint).

### Specifying scope at `init`

`init` creates new state from a `command` field containing the chat command and a prepared `stages` list. For each stage, supply a nonempty `tasks` list and a `scope` array listing the paths it may edit. For a single stage you can omit `stages` and use top-level `scope` instead. The command's task text then becomes the stage's only task.

- In `scope` and `read_scope` use paths relative to the project root, with forward slashes and no `.` or `..` components. A trailing `/` denotes a subtree, for example `src/`.
- For OpenRouter, `read_scope` supplements `scope` when the working copy is prepared. Omitting `read_scope` includes all eligible project files. With `read_scope: []` only `scope` is included. A stage-level value overrides the top-level setting. Exclusions for secrets and internal files apply in either case.
- For strict read-only work, set `readonly: true` and leave `scope` empty. In ordinary mode you may use an empty `scope` for a checks-only stage where no diff is expected. A nonempty OpenRouter `scope` means acceptance expects changes.
- A native subagent has no OpenRouter snapshot: supplying `read_scope`, `host_commands`, or nonempty `required_checks` or `environments` at `init` returns `external_only`. Verify the result directly in the project.
- For `openai`, the orchestrator puts the verified native model ID in `resolved_model`. Optionally set `task_type` to group statistics. It defaults to `implementation`.

```powershell
@'
{
  "command": "$orchestrator provider=openrouter model=deepseek/deepseek-v4.1-flash-1214 -- Read README.md",
  "readonly": true,
  "scope": [],
  "read_scope": ["README.md"],
  "task_type": "analysis"
}
'@ | python -I -B $script init
```

`init` returns an `id` and, if there are multiple stages, a `plan` path. For a single stage, `plan` is `null`. The example above creates state for a read-only task. For a multi-stage task, `stages` defines the order of the groups; the executor completes each group up to its checkpoint.

```powershell
@'
{
  "command": "$orchestrator provider=openrouter model=deepseek/deepseek-v4.1-flash-1214 iterations=2 -- Fix the timer and add tests",
  "read_scope": ["pyproject.toml", "src/", "tests/"],
  "stages": [
    {"tasks": ["Fix the timer calculation", "Check existing tests"], "scope": ["src/timer.py"]},
    {"tasks": ["Add an overflow test"], "scope": ["tests/test_timer.py"]}
  ]
}
'@ | python -I -B $script init
```

For a single-stage run without a Markdown plan, pass the ID directly to `status`, `resume` and `run`. For multi-stage runs either the ID or the plan path returned by `init` will work.

## Verifying an OpenRouter stage locally

If isolation prevents access to the virtual environment or tools, use `verify ID` to record checks you ran on the host. This action is available when the stage is `blocked` or in `review`. For `interrupted`, open the saved snapshot with `review ID` first.

1. Run `status ID` and `diff ID`, review the changes against the stage requirements, and save `changes.digest` before testing.
2. Run the required commands against the saved `work` snapshot with host dependencies. Verify they use source files from that snapshot. Record commands, exit codes and a brief result.
3. Pass the results to `verify ID` on stdin. `verify` records checks you have already run; the `command` field is stored as text.
4. In `review`, complete acceptance with `accept ID`. It rechecks the base and working snapshot before transferring files.

```powershell
$script = '.agents/skills/orchestrator/scripts/orchestrator.py'
$id = '0123456789abcdef'
$snapshot = python -I -B $script status $id | ConvertFrom-Json
# Run the checks in work and fill in the report with the actual results.
@{
    digest = $snapshot.changes.digest
    reason = 'The worker sandbox could not access the host virtual environment.'
    report = @{
        status = 'done'
        done = @(1, 2)
        summary = 'Reviewed T1 and T2 on the saved snapshot. No build required.'
        build = 'skipped'
        tests = 'passed'
    }
    checks = @(
        @{ kind = 'tests'; command = 'python -m pytest -q -p no:cacheprovider'; exit_code = 0; summary = '193 passed' }
        @{ kind = 'other'; command = 'ruff check src'; exit_code = 0; summary = 'All checks passed' }
    )
} | ConvertTo-Json -Depth 6 | python -I -B $script verify $id
```

Each `passed` value in `build` or `tests` must have a successful command of the corresponding `kind`. Use `other` for Ruff, mypy and additional checks. Include every command required by the stage specification. Use `skipped` only for checks that do not apply, and explain why in the report. A nonzero exit code or a snapshot mismatch prevents the new report from being saved. `report.local_verification` records the reason, snapshot digest and checks. After acceptance, this report and the original `executor_report`, if present, are available in the stage history in `state.json`. This step does not rerun the model or use a correction attempt.

## Recovering a blocked OpenRouter stage

If the status is `blocked`, read `status ID` and `diff ID`. The reasons are listed in `report.issues`. For example, a two-item stage with `done:[1]` yields `incomplete_done`, `expected_done:[1,2]` and `missing_done:[2]`. A test failure is reported separately as `failed_tests`. If changes are needed, send feedback to `fix ID`.

If the implementation is already complete, review every item and rerun the problematic checks against the saved `work` copy. Make sure imports resolve to that copy. Write your own report listing the commands, results, reasons for discrepancies and any skipped checks. PowerShell example after successfully checking two items:

```powershell
$script = '.agents/skills/orchestrator/scripts/orchestrator.py'
$id = '0123456789abcdef'
'{"report":{"status":"done","done":[1,2],"summary":"T1 and T2 verified in work. Host pytest passed with project dependencies missing in sandbox. No build required.","build":"skipped","tests":"passed"}}' | python -I -B $script review $id --independent
```

A previously failed or unconfirmed check must now be `passed`. The script checks report completeness, whether the base and working copy are unchanged, that the diff is nonempty and that changes stay in scope. The orchestrator runs the tests itself. You cannot `accept` directly from `blocked`.

Moving to `review` does not invoke a model, use a correction attempt or transfer files. Inspect the result, then run `accept ID` separately. The stage history retains the original `executor_report` and the independent `report`, including the orchestrator's role and review time.

## Recovering an interrupted OpenRouter stage

1. Run `status ID` and `diff ID`. For `outside_scope`, `detail` lists the disallowed paths. Inspect them in the saved copy. pytest, Ruff and mypy caches are excluded even for older snapshots.
2. For local review, run `review ID`. The original base must still match the project. A writable stage needs a nonempty, in-scope diff; an interrupted read-only stage may have an empty one. The script leaves checks `unverified`. Confirm required checks with `verify`. For a recovered read-only stage, `verify` is required even if you are accepting an empty diff.

   If Windows refuses to rename a fully copied snapshot, the orchestrator uses the directory under its `candidate` name. Use `work_path` in the output of `run`, `review` or `status` to find the working directory for checks. `snapshot_warning` identifies the operation and OS error code. Copy failures are recorded as `snapshot_io`; a partial copy does not become a working snapshot. For an older interrupted read-only run with a `candidate` but no `work`, `review` can open the candidate if all eligible files match `base` in hash and mode.
3. If changes are needed, pass JSON on stdin to `fix ID`; for example, `{"feedback":"Use TOMLKit for targeted edits and verify that comments are preserved."}`. You can do this directly from `interrupted` as well. Only a subsequent `run ID` invokes the executor.

For an external executor, `running` means the controller process is active. `status ID` reads atomic snapshots without taking the lock and shows the current attempt's `progress` and `interim_report`. The executor's checkmarks in `interim_report.done` are provisional. When creating a new plan, split a large assignment into small `tasks` within one stage, such as implementation, integration, regression tests and documentation.

If the controller process disappears, `status` shows `interrupted` with reason `controller_exited`. This read does not change the plan or remove a leftover lock. Before recovery, check that the processes have exited and match the attempt number to the snapshot. On an orderly exit, `progress.json` contains `phase=finished` and the result.

While a run is active, inspect `.codex-orchestrator/runs/ID/STAGE_NUMBER/progress.json` (stage numbering starts at 1). Every 30 seconds it updates the timestamp, attempt number, number of files with changed metadata and time since the last change. The file contains the latest observation; use `status` for the outcome. By default, progress is also written to stderr. For automated waiting, use `--quiet-progress` and one blocking tool call. stdout contains the final JSON. Whether continuous waiting is available depends on the client.

For the external executor, the stage directory normally holds the working copy in `work` and the original snapshot in `base`. Verification uses `git diff --no-index` and checksums. On acceptance, the script transfers changes only within the agreed paths. The Git index is untouched. The native executor still works on the project files themselves. Commit and push require user permission.

## Interim reports and required OpenRouter checks

Alongside `progress.json`, the script atomically updates `interim-<attempt>.json` every 30 seconds and at the end of the run. The file records completed item numbers, paths with changed metadata, a short note from `WORKER-REPORT.md` and available command results. The note is limited to 8 KiB of UTF-8 text. Its latest version is available to the next attempt. These internal files are not transferred into the project. Compare `interim_report.attempt` with `attempt` from `status` and inspect the actual diff.

At `init`, you can specify environments and required host checks for the entire plan or an individual stage.

```json
{"environments":{"K":"C:/core/Scripts/python.exe","G":"C:/gui/Scripts/python.exe"},"required_checks":{"K.lint":"other","K.full":"tests","G.target":"tests","G.full":"tests"}}
```

Identifiers are at most 64 ASCII letters, digits, periods, hyphens or underscores, and start with a letter or digit. The allowed check kinds are `build`, `tests` and `other`. Before launching, the script checks whether the interpreter file exists and falls within an explicitly supplied tool directory. A `provided` result does not guarantee dependencies will import inside isolation. For `host_only` and `unavailable` environments without an explicit list, the script adds a `tests` check named for the environment. Legacy task notation such as `K C:/core/Scripts/python.exe` is still supported.

`status.pending_verify` lists required checks. Submit all results for the current digest in one `verify` call. In `checks`, add the corresponding required `id` to each command and retain `kind`, `command`, `exit_code` and `summary`. After an MSYS failure, a key such as `msys.pytest.2` refers to the second command of the attempt. `accept` rejects an unverified stage even in `review`. The host reviews the code in `work` and runs the commands independently.

## Feedback after review

For a writable OpenRouter stage, pass correction feedback on stdin to `fix ID` in this form:

```json
{"feedback":"Fix the verification failures.","findings":[{"id":"K.lint","command":"ruff check src","exit_code":1,"path":"src/main.py","line":21,"summary":"F821: missing import."},{"summary":"Update the documentation."}]}
```

`feedback` must be nonempty. If supplied, `findings` contains 1–64 items; only `summary` is required on each item. A line number needs an accompanying path, and an integer exit code needs a command. The external executor receives this data: exclude secrets and raw logs. The commands in the feedback do not execute automatically.

Each `fix` creates new F items in `WORKER-CHECKLIST.md`. With only `feedback` and no findings list, it creates F1. T checkmarks are preserved; `fix_done` and `fix_total` track correction progress separately. F items are informational: review all findings before acceptance. In interim and progress data, `summary_attempt` identifies the attempt that last changed the text. A value of `null` means that there is no text or its origin is unknown.

The `pytest-plugins` action reads pytest-qt registration from the selected Python interpreter's metadata and checks plugin autoload variables and `PYTEST_ADDOPTS` without running tests. Check project settings and explicit command flags separately. With autoload enabled, do not add `-p pytestqt.plugin` again.

### Tracking host checks

In the report, distinguish `attempt` (the run-wide attempt number) from `stage_attempt` (the attempt within the stage). `awaiting_verify` means the implementation is ready for independent review and required host checks. You must still `verify` before `accept`. Send actual defects back via `fix`.

For each required ID, prefer `host-check ID --run` with `{"digest":"<changes.digest>","id":"G.full"}` (and `retry_reason` on repeat). The controller runs only an approved entry from `host_commands` inside `codex sandbox` with network disabled, no `OPENROUTER_API_KEY`, and a disposable copy of `work` so build artifacts do not change `changes.digest`. On Windows, each `host_commands` command for `--run` may contain only variable/environment assignments (such as `$env:X='1'`) followed by a single pipeline; multi-command chains, loops, `if`, and `try` are rejected before launch with `unsupported_compound_powershell`—define multiple steps as separate `host_commands` checks. On Unix, `/bin/sh` enables `pipefail` when supported; on minimal POSIX shells without `pipefail` (such as `dash`), avoid piping check output so a failing upstream command is not masked. Interpreters from `environments` receive read-only access only. Explicit `--tool-dir` directories grant narrowly scoped dependencies: Cargo homes (including `bin`-only homes) expose only `bin`, `registry`, and `git` read-only (never root, credentials, or config); PlatformIO keeps `penv`, `python3`, `packages`, and `platforms` read-only with write only to `packages.lock`/`platforms.lock` and a temporary `PLATFORMIO_CORE_DIR`; an explicit `node_modules` directory copies internal directory links/junctions with cycle detection (`node_modules_link_cycle`) and rejects escaping links (`unsafe_node_modules_link`). The controller preserves native exit codes (while `2>&1` stderr output with exit code 0 passes and unhandled cmdlet errors fail), kills the full process tree on timeout, records elapsed time, saves a bounded sanitized output tail (`host-check-<id>-<n>.log`, max 16 KiB), and parses reliable test/warning counters. If `codex` is missing from `PATH` (`codex_binary_required`), isolation fails (`sandbox_unavailable`), or `host_commands` lacks the key (`host_command_required`), the failed attempt is recorded in `host_log`; show the reason and command and ask the user for explicit consent before running outside the sandbox.

For compatibility, manual `start`/`finish` events and unbacked `verify` checks for OpenRouter stages require `unsandboxed: true` after explicit user consent (otherwise `host_check_consent_required`) and are marked `self_reported: true` and `unsandboxed: true`. Retrying on the host after a failed sandbox attempt requires `retry_reason` and keeps both attempts in history. Do not send secrets, private paths or full logs. The following are two separate calls:

```json
{"event":"start","digest":"<changes.digest>","id":"G.full","command":"python -m pytest -q","unsandboxed":true}
```

```json
{"event":"finish","digest":"<changes.digest>","id":"G.full","exit_code":0,"summary":"1256 passed, 12 warnings","passed":1256,"warnings":12,"warning_categories":{"Qt":12}}
```

Record unsuccessful attempts as well. For a native crash, set `native_crash=true` and supply the actual nonzero `exit_code`. A repeated `start` requires `retry_reason`. Do not repeat a check until it happens to pass. Use `status` to check `host_progress.current`, `completed`, `remaining`, `results` and `runs`. Before acceptance, review `flaky`, `native_crash`, `requires_attention`, `warning_delta` and warning categories. Report instability even if a retry passes. If all required commands have been recorded, use `"checks":["recorded"]` in `verify` with the usual `digest`, `reason` and `report`.

If a test passes alone and fails in the full suite, reproduce the smallest pair in its original and reverse order in separate processes. Check shared fixtures, state cleanup, background tasks and Qt event-loop shutdown. Verify the fix in the original order and with the full suite. Do not conceal a failure by reordering or excluding tests.


`host-check` events are records, not command executions. A stage can have one active check. `remaining` describes command execution; `pending_verify` describes snapshot attestation. The `verify` report stores all attempts in `local_verification.runs` and a per-key summary in `host_results`. A `fix` keeps the previous snapshot's log in `past_host_logs`. The older `verify` format without events is still supported, but it does not reconstruct unknown retries.

`flaky` means a result passed after failing for the same ID on the same snapshot. Investigate the cause. The Windows codes `0xC0000005`, `0xC0000409` and `0xC0000374` set `native_crash` automatically. `warning_delta` compares the warning count with the last accepted stage that had data for that ID. It is `null` when no comparison is available. Pass zero when you have verified there were no warnings.

### Recording commands and splitting a test suite

At `init`, supply `required_checks` and `host_commands` with matching keys. For an older `ready` stage with no attempts or commands yet, you can call `plan-checks ID` once, passing an object such as `{"G.full":"python -m pytest -q"}` on stdin. Include all declared keys. Stages that are already underway remain compatible without a command list. Inspect `status.check_plan` and `preflight-N.json` in the stage directory. The snapshot records the environments, MXC probe result and initial T and F checkmarks. Planned commands stay local. To share sanitized diagnostics with the executor, supply them separately in `findings`.

If splitting the full suite is allowed, retain the original command as the suite identifier. These two `host-check` events record a retry in two processes after a failure:

```json
{"event":"start","id":"G.full","digest":"<digest>","command":"python -m pytest -q","retry_reason":"Shared Qt process crashed","part_commands":["python -m pytest core","python -m pytest gui"]}
```

```json
{"event":"finish","id":"G.full","digest":"<digest>","exit_code":0,"summary":"Two separate processes","collected":1291,"parts":[{"command":"python -m pytest core","exit_code":0,"passed":970,"failed":0,"skipped":1,"deselected":5},{"command":"python -m pytest gui","exit_code":0,"passed":315,"failed":0,"skipped":0,"deselected":0}]}
```

Compare the partitions by test ID. Equal counts alone do not rule out overlaps. For a successful check, the sums of `passed`, `failed`, `skipped` and `deselected` add up to `collected`; `failed` and all part exit codes are zero. On failure, record the actual results of the parts already run and a nonzero overall exit code. Send `"checks":["recorded"]` to `verify`. The `verify-N.json` report contains this snapshot's history and logs from the stage's previous corrections. `accept` compares the report to the saved state and returns `verify_report` and `transferred_paths`. The report reference is empty if no local verification took place.

For a single run, `finish` can include just the counts you know: `passed`, `failed`, `errors`, `skipped` and `deselected`. Supplying `collected` or `parts` triggers collection reconciliation. `errors` counts pytest errors separately from test failures. On `invalid_collection` or `collection_mismatch` with a nonzero exit, `runs` retains the exit code and summary, while `collection_error` explains why `reported_counts` could not be reconciled. On a zero exit, `finish` returns an error and exposes the results in `current.unvalidated_finish`. Correct the collection data and repeat `finish` for the same `start`. Until that event is closed, `verify` is blocked.

### Refreshing the base before verification

If a dependency of an OpenRouter stage in `awaiting_verify` or `review` was fixed separately in the main project, call `refresh-base ID` and pass JSON on stdin:

```json
{"digest":"<previous changes.digest from status>","paths":["src/gui/jobs.py","tests/gui/test_gui_jobs.py"],"reason":"Separate fix for the Qt worker lifetime"}
```

The command copies the specified project paths into the current stage's `base` and `work` and records a new digest. Call it before manually editing the snapshots. The `paths` list must exactly match changes to the files included in the copy relative to the old base. Modified, added and deleted files are supported. Refresh is rejected if the executor has already changed a listed file (`base_refresh_overlap`). Git-ignored artifacts do not cause `review_changed`. The executor must have finished, with no host check active.

The attempt number and correction limit are preserved. Prior `host_log`, `local_verification`, and `verify_report` become invalid and are archived (`past_host_logs` and, for `review`, `previous_reviews`); when called in `review` on a stage with required checks, the stage returns to `awaiting_verify` (updating the Markdown plan for multi-stage runs), whereas on a stage without required checks it stays in `review`. `status.base_refreshes` and the next `verify` report record the refresh. Rerun required checks on the new snapshot. After `verify` and `accept`, only executor changes still present in the stage diff are transferred to the main project.

### Recovering or aborting an interrupted `accept`

`accept ID` records an `accept-tx.json` transaction journal before transferring files, writing `state.json`, or updating the Markdown plan. If `accept` is interrupted, `status ID` observes without repairing and reports `accept_pending: true` with `accept_transaction` (`conflicting_paths` and `hint`); other mutating actions fail with `accept_pending` containing the same details.

- Repeat `accept ID` to finish the acceptance. If `state.json` already equals `new_state`, acceptance has already committed: project files are neither rechecked nor overwritten, and recovery only finishes the plan update and removes `accept-tx.json`.
- If `state.json` is still `old_state` and one or more files match neither `base` nor `work`, `accept ID` fails with `project_changed` listing `conflicting_paths` and suggesting both `accept ID` (after resolving conflicts) and `accept ID --abort`.
- Run `accept ID --abort` **only on explicit user request**. It restores only files still equal to `work` back to `base`, leaves foreign edits untouched, removes `accept-tx.json`, leaves the stage in `review`, and returns `reverted_paths`, `already_base_paths`, and `conflicting_paths`. An interrupted rollback records `aborting: true` so normal `accept ID` refuses with `accept_pending` until `accept ID --abort` finishes. Once `state.json` equals `new_state`, `--abort` refuses with `accept_already_committed`. After rollback completes, `refresh-base` and a new `accept` can proceed (once conflicts are resolved).

### Native (`provider=openai`) scope checks and `acknowledge-outside`

On the first `run` of a native stage, the controller saves the eligible project index in `.codex-orchestrator/runs/<id>/<stage>/native-base.json` (excluding caches, tool/artifact directories, and Git-ignored artifacts) and keeps it unchanged across `fix` and retry runs. At `report`, any eligible change outside `scope` (or any eligible change for `readonly: true`) blocks the stage with issue `outside_scope` and the sorted file list without reverting anything. Non-skipped `build`/`tests` claims are marked `self_reported: true` and `verification` (`"self_reported"`). Legacy native runs started without a baseline continue to work.

If the user confirms the listed `outside_scope` changes were intentional edits made outside the executor, exit `blocked` explicitly with `acknowledge-outside ID`:

```json
{"paths":["README.md"],"reason":"My own edit made during the stage"}
```

`paths` must exactly match the current unacknowledged `outside_scope` list (otherwise `outside_scope_mismatch`). The command records each file's current fingerprint without modifying project files, clears `outside_scope` (returning to `review` when no other issues remain, or staying `blocked` with remaining issues), and re-triggers `outside_scope` if an acknowledged file changes again. If all outside-scope edits were already reverted by the user so none remain, `acknowledge-outside ID` accepts `"paths": []` with a `reason` and clears `outside_scope` without consuming a correction (even when `corrections == iterations`).

### Command recognition notes

`provider.verification_commands` recognizes cross-compilers matching `*-gcc` and `*-g++` (such as `riscv-wch-elf-gcc` and `riscv-none-embed-gcc`), `ninja`, `go build`, `go test`, `cargo check`, `mvn test` / `mvn -V test` (and `mvnw`), and `npm`/`pnpm`/`yarn run test`. `-V` is treated as `--version` only for tools where it prints version and exits (`pytest`, `cargo`), so `ctest -V` (`--verbose`) and `mvn -V test` (`--show-version`) confirm tests while `mvn -v test` and `mvn --version test` do not. Non-building and info-only commands (`make clean`/`distclean`/`mrproper`/`help`, `make -n`/`-q`/`-v`/`-t`, `ninja -n`/`-t`/`clean`, `--version`, `--help`, `-h`, `--dry-run`, `gcc -v`/`-dumpversion`/`-E`, `cargo check --dry-run`, `cargo test --list`/`--no-run`/`-V`, `pytest -V`, `go build -n`, `go test -list`/`-c`, `cmake --build --target clean`, `pio run -t clean`, `mvn clean`, `mvn test -DskipTests`) do not confirm results. Compound commands still return `combined_command` and do not confirm results.
