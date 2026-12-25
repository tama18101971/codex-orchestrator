# OpenRouter in Codex Orchestrator

[Русская версия](ru/openrouter.md)

## Setup

You need Git, Python 3.11 or later, and a Codex CLI executable that supports `--no-daemon`, `--ignore-user-config`, `--no-subagents`, `--strict-config`, named permission profiles, and JSONL. The configuration was tested on Windows 11 with Codex Desktop 26.1215.2850.0 and codex-cli 0.179.0-alpha.5.1. Check `codex --version`, `codex --help`, and `codex exec --help`. On Windows, `codex.exe` must be on `PATH`; the orchestrator does not use `.cmd` or `.bat` wrappers.

1. Create a key in [OpenRouter](https://openrouter.ai/settings/keys). Store it only in the `OPENROUTER_API_KEY` environment variable. Do not send the value in chat or put it in a `.env` file, project configuration, or command text.
2. On Windows, open **Edit environment variables for your account**, add the variable, then fully quit and reopen Codex Desktop. For a session-only key in PowerShell 7, run `$env:OPENROUTER_API_KEY = Read-Host -MaskInput` and start the client from that shell. In Bash, use `read -rs OPENROUTER_API_KEY`, then `export OPENROUTER_API_KEY`, and start the client from the same shell.
3. In the environment that runs the script, check only whether the variable is present. In PowerShell, `[bool]$env:OPENROUTER_API_KEY` should return `True`. In Bash, use `test -n "$OPENROUTER_API_KEY"`. If the parent client filters out API keys, the script returns `missing_key`. Do not disable filtering for all commands or paste the key into a prompt.
4. Install the skill in the target project and open a new session. See the [command guide](usage.md) for a run with explicit effort. Selecting a paid model ID authorizes its use through the end of this task. Use a separate project without confidential data for testing.

## Check a key's remaining limit

In the target project's Codex session, invoke `$openrouter-key-balance`. No active task, executor, or model selection is needed. The skill replies in the language of your conversation. To run the same check directly from the project root (Python 3.11+):

```text
python -I -B .agents/skills/openrouter-key-balance/scripts/check_balance.py
```

The host reads `OPENROUTER_API_KEY` from its environment and makes one read-only HTTPS request to `https://openrouter.ai/api/v1/key`. The script does not follow redirects, call a model, or start a run. On success it prints only `limit` (the key's configured cap) and `limit_remaining` (the amount left under that cap), both in USD. For example, `{"limit": 10, "limit_remaining": 0}` means that no allowance remains. When both values are `null`, the key has no key-specific cap; that does **not** mean the account has unlimited credits. A failed check is not a zero balance: the script exits unsuccessfully with a sanitized error, not the raw response. Do not paste the key or dump environment variables to troubleshoot it.

This is not account credit or accumulated spend. For spending to date, the existing `orchestrator.py usage` command is unchanged. For the distinction and reset windows, see [OpenRouter's limits reference](https://openrouter.ai/docs/api/reference/limits).

## Automatic budget pause

The manual balance skill only reports the key limit (`GET /api/v1/key`), not the account balance. For paid `provider=openrouter` tasks (including previously saved paid runs without a stored `budget`), automatic budget protection is **active by default** with a `0.50` USD reserve and a `60`-second check interval. Specify `reserve_usd` to override the default, and `budget_interval` (`1`–`3600` whole seconds, default `60`) to adjust polling; `budget_interval` does not require `reserve_usd` on paid models. `:free` models run without a guard unless you pass `reserve_usd` explicitly (passing `budget_interval` without `reserve_usd` on `:free` returns `reserve_required`). `provider=openai` is unchanged (`reserve_usd` and `budget_interval` return `budget_requires_openrouter`).

```text
$orchestrator provider=openrouter model=z-ai/glm-5.3-flash reserve_usd=1.00 budget_interval=30 -- Inspect README.md
```

### Account balance and `OPENROUTER_MANAGEMENT_KEY`

OpenRouter's `GET /api/v1/key` reports only `limit_remaining` (the key's own cap) and `effective_budget.remaining_usd` (guardrail, workspace, and key budgets), not the account balance. To check total account credits (`total_credits - total_usage`) via `GET /api/v1/credits`, the host reads `OPENROUTER_MANAGEMENT_KEY` if set (otherwise it tries `OPENROUTER_API_KEY`). A personal key created by the account owner or an organization admin may already access `/api/v1/credits`, so a separate management key may not be needed in that case.

1. Create an **account-level** Management API key on [OpenRouter Management API Keys](https://openrouter.ai/settings/management-keys) (workspace-scoped management keys receive `403` on `/api/v1/credits`). Set an expiration date. A management key cannot call inference models; the controller uses it **only** for `GET /api/v1/credits` and excludes it from Codex CLI, the executor sandbox, child processes, logs, state files, command arguments, and Git.
2. Set `OPENROUTER_MANAGEMENT_KEY` **for the current session only** — do **not** use `setx` or a persistent user environment variable, because persistent user variables can be read by other processes running under your account:
   - PowerShell 7: `$env:OPENROUTER_MANAGEMENT_KEY = Read-Host -MaskInput` (then start Codex / the controller from that shell).
   - Bash: `read -rs OPENROUTER_MANAGEMENT_KEY && export OPENROUTER_MANAGEMENT_KEY` (then start Codex / the controller from that shell).
3. Check only presence, never print the value: `[bool]$env:OPENROUTER_MANAGEMENT_KEY` (PowerShell) or `test -n "$OPENROUTER_MANAGEMENT_KEY"` (Bash).

### Guard rules and pause behavior

The host checks `/api/v1/key` and `/api/v1/credits` concurrently (bounded by `observation_timeout`, 12 s by default) in preflight, before each billed POST, during active polling (`watch()`), and on explicit `resume`. Remaining funds equal the minimum of all known non-`null` values among account balance, `limit_remaining`, and `effective_budget.remaining_usd`. `null` means no limit (not `0`); negative values pause immediately.

- **Without `OPENROUTER_MANAGEMENT_KEY` (or when it is rejected with `401`/`403`):** the controller emits one explicit warning (`management_key_missing` or `management_key_rejected`), stops calling `/api/v1/credits` for that run (rechecked on explicit `resume`), and:
  - if the key has a spend limit, continues using the key limit and `effective_budget`;
  - if the key has **no spend limit** (`limit` and `limit_remaining` are `null`), pauses with `no_key_limit` even if `effective_budget` exists. Set an account-level `OPENROUTER_MANAGEMENT_KEY` or configure a spend limit on `OPENROUTER_API_KEY`.
- **Network errors, `429`, `5xx` from `/credits`:** follow the same policy as `/key` (one retry during active checks/POST, pause otherwise; unknown values are treated as neither `0` nor infinity).
- **Relay `error.metadata.limit_source` backup (`402`/`403`):** `openrouter_credits`, `openrouter_key_limit`, `openrouter_guardrail_budget`, and `openrouter_workspace_budget` trigger `paused_budget` (forwarding status and body unchanged without logging the body). For `openrouter_credits` with `reason = weight_exceeds_budget`, the message explains that a single request exceeds the available budget even with a positive balance: reduce prompt/`max_tokens` or add credits before resuming. `openrouter_in_flight_budget` does **not** pause: the relay retries up to 3 times honoring `Retry-After` (default `5` s, max `60` s, never exceeding the run `deadline`; interrupted immediately on pause/stop) and ends the stage as `interrupted` with `openrouter_in_flight_budget` if exhausted. `403` without or with an unknown `limit_source` passes through without pausing; `402` without a known `limit_source` keeps `provider_payment_required`.

If the remaining amount reaches or drops below the reserve, or cannot be verified, the guard blocks new paid requests. Work already in flight can still be billed: other repositories may share the same key and OpenRouter's accounting can lag. Set a provider-side key limit if you need a hard spending ceiling.

On a pause, the orchestrator preserves the current work and last known checkpoint and gives the executor bounded time to stop. A partially completed stage is **not accepted**. Fix the issue or raise the available balance/limit above the reserve, open the same repository (even in a fresh chat), and type `$orchestrator resume`. Resumption is explicit, uses the same run ID, and rechecks the key limit, account balance, and saved files. Accepted stages are not repeated. The controller does not promise to resume an interrupted model request mid-generation. Use `$orchestrator status` to inspect `budget_pause.source`, `limit_source`, `error_reason`, `remaining_usd`, `reserve_usd`, `message`, and `credits_warning` without calling a provider.

If the worker stops in the middle of a checklist write, the controller retains both completed tasks and completed review fixes from the same valid checkpoint. If a multi-stage budget pause is interrupted between saving state and updating the plan, status remains read-only. The next locked command can finish the interrupted write only when the exact recorded state and plan still match. If either file was edited, inspect the difference rather than overwriting it.

## Choosing an endpoint

To pin a provider for every request in a task, specify one exact `tag` from the [GLM-5.3-Flash endpoint catalog](https://openrouter.ai/api/v1/models/z-ai/glm-5.3-flash/endpoints) or the corresponding catalog for your model. Include the suffix to select a specific variant. Under [OpenRouter’s routing rules](https://openrouter.ai/docs/guides/routing/provider-selection), a provider’s base name can cover multiple variants.

```text
$orchestrator provider=openrouter model=z-ai/glm-5.3-flash endpoint=crusoe/fp4 effort=low -- Read README.md
```

To check the model, tag, and effort without generating a response, run this from the project root in PowerShell:

```powershell
'{"model":"z-ai/glm-5.3-flash","endpoint":"crusoe/fp4","effort":"low"}' | python -I -B .agents/skills/orchestrator/scripts/orchestrator.py check
```

Before a run, the script checks the exact tag, catalog status, tool support, and requested reasoning level. For `:free` models it also checks that input and output prices are zero. On `endpoint_unavailable`, the `detail` field lists the model’s active tags. A catalog entry does not guarantee access for a specific account or a successful call.

With an endpoint set, the script opens a local Responses relay on a random port on `127.0.0.1` for the duration of the run. The CLI gets a temporary token. The relay accepts requests only for the selected model and forwards them over HTTPS to a fixed OpenRouter address using the real key. It adds `"provider":{"only":["crusoe/fp4"],"order":["crusoe/fp4"],"allow_fallbacks":false}`, substituting the selected tag, to every request, including continuations after tool calls. Redirects are disabled. The run fails if the local port cannot be opened. `endpoint_mismatch` means metadata identified a different provider. `endpoint_unconfirmed` means the relay received no successful HTTP response.

The tag is stored in the plan, `status`, and [statistics](statistics.md); you do not need to repeat it when correcting or resuming a plan. To pin a route for the first time or change providers for the same model, [resume the plan](usage.md#from-task-to-acceptance) with an explicit `endpoint`. The script checks the tag against the catalog before saving it and again before launch. Earlier statistics entries retain the route used for each attempt.

## What runs without an endpoint

The isolated process gets the equivalent of the configuration below through per-run CLI settings. This is a reference, not a change to make to your global `config.toml` or ChatGPT authentication.

```toml
model_provider = "openrouter"
[model_providers.openrouter]
name = "OpenRouter"
base_url = "https://openrouter.ai/api/v1"
env_key = "OPENROUTER_API_KEY"
wire_api = "responses"
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
```

The CLI reads the assignment from stdin, receives the exact model ID through `-m`, and emits an event stream through `--json`. A temporary environment uses its own configuration directory, without the user profile, MCP, plugins, notifications, or parent chat. The external model receives the CLI’s own system instructions. The key is available to the CLI process, not to the commands run by the executor. Child-process output is handled in memory. Raw stdout, stderr, and task text are not written to the log.

Command permissions cover the minimum required system paths and the temporary workspace. Windows uses MXC. The run stops if a suitable sandbox is unavailable. The controller needs network access to the catalog, and the CLI needs it to reach the model; executor commands have no network access. On Windows, run the controller on the host with the client’s permission. First verify the provenance of the scripts and the paths to Python and `codex.exe`. The orchestrator rejects a `codex.exe` located inside the working project.

### Checking MXC startup

Every Windows OpenRouter run checks the worker profile before contacting the API, creating a snapshot, or incrementing the attempt number. The script runs the system `cmd.exe` with AutoRun disabled through `codex sandbox` in an empty temporary workspace. It expects exit code zero and a random marker string. The probe uses the worker’s filesystem and network rules. It does not read project contents, receive the key, or verify the external provider.

To diagnose the sandbox without running a model, run this from the project root:

```powershell
python -I -B .agents/skills/orchestrator/scripts/orchestrator.py probe
```

Use `probe ID` to honor the plan’s `readonly` setting. Repeat the `--tool-dir` arguments planned for the run. The probe timeout is 20 seconds; a smaller `--timeout` shortens it. Other operating systems return `not_applicable`.

If the probe fails during `run`, inspect `detail.source=mxc_probe` and `detail.reason`. The `usage.jsonl` entry records `sandbox_probe=failed` and `launches=0`. The previous plan status and snapshot are preserved. Once the probe succeeds, you can run the same stage without `fix`.

- `mxc_0x800706d9` means Windows returned HRESULT `0x800706D9`. This can happen under nested isolation. Compare it with the result of a probe on the host.
- `mxc_service_unavailable` indicates a failure to access the isolation service. Check whether it is available on the host.
- `mxc_probe_timeout`, `mxc_launch_failed`, `mxc_environment_failed`, and `mxc_probe_failed` indicate a timeout, a process launch failure, failure to create the environment, and another probe failure, respectively.

If the host probe fails, stop. The script does not elevate its privileges or change isolation mechanisms. If an error occurred after the executor started, check the status and diff before deciding whether to retry.

### Toolchains

Prepare dependencies for PlatformIO, ESP32, and CH32V003 in advance. If needed, the orchestrator can pass the repeatable `--tool-dir <directory>` argument to `run` to grant read access to a specific installed SDK or compiler. Specify only trusted tool directories that contain no secrets. If the project needs a separate build cache, ask the executor to place it under `.pio` or `build` inside the temporary copy. These checks do not include flashing devices.

## Models and effort

The script checks the [public catalog](https://openrouter.ai/api/v1/models) for an exact ID, tool support, context size, maximum output, and indicators of structured-response support. The context window is passed to the CLI; the server determines the effective output limits. The assignment is capped at 64 KiB and also limited by the context size, conservatively treated as a byte threshold. This is not a token count. A CLI warning about fallback metadata concerns local metadata. The script does not select a different model.

When `reasoning.supported_efforts` is a list, only listed levels that the CLI supports are allowed. A value of `null` permits levels supported by both the gateway and the CLI. If the field is missing or the list is empty, effort cannot be selected explicitly. `mandatory` rules out `none`. If you omit `effort`, the script does not pass `model_reasoning_effort`. An unsupported value produces `unsupported_effort` with the alternatives in `detail`. See the [OpenRouter reasoning guide](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens) and [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).

A free ID must appear in full in the catalog with zero input and output prices. At the time of the audit, `qwen/qwen3-coder:free` was absent and `deepseek/deepseek-v3.2` was available without effort selection. The list changes. Only an actual call tests whether the model handles the CLI’s complete tool set. The API may reject unsupported tools or parameters. See the [Responses API](https://openrouter.ai/docs/api_reference/responses/overview) and the [guide to `:free` variants](https://openrouter.ai/docs/guides/routing/model-variants/free).

## Free live check (no spending)

Use a separate test repository with `README.md` and keep `OPENROUTER_API_KEY` set only on the host. No model call is charged in any of the three cases below (each stops at preflight before calling the catalog or model):

1. **Pause when `reserve_usd` is above account balance while key limit is higher (or unlimited):**
   Ensure your API key's `limit_remaining` is strictly greater than your account balance (or `limit` is `null`), set `OPENROUTER_MANAGEMENT_KEY` for the session, and pick a paid model ID with `reserve_usd` above your account balance (for example, between the account balance and `limit_remaining`, or simply above the balance if the key has no limit):
   ```text
   $orchestrator provider=openrouter model=<paid-model-id> reserve_usd=<above-account-balance> -- Read README.md
   ```
   Expected: `status: paused_budget`, `budget_pause.source: "account_balance"`, `budget_pause.remaining_usd` showing the account balance, and `attempt: 0`. This reproduces the exact original case where the key limit has not run out yet but the account balance is low.
2. **Default `0.50` USD reserve:**
   On the same paid model without `reserve_usd`:
   ```powershell
   '{"command":"$orchestrator provider=openrouter model=<paid-model-id> -- Read README.md","readonly":true,"scope":[]}' | python -I -B .agents/skills/orchestrator/scripts/orchestrator.py init
   ```
   Check `status <id>`: `budget.reserve_usd` must be `"0.50"` and `budget.poll_seconds` must be `60`. (Do not invoke `run` unless you intend to execute a paid request, or verify preflight only when balance is `<= 0.50` USD.)
3. **Key without spend limit and without `OPENROUTER_MANAGEMENT_KEY` -> `no_key_limit`:**
   In a fresh shell without `OPENROUTER_MANAGEMENT_KEY` (`Remove-Item Env:OPENROUTER_MANAGEMENT_KEY -ErrorAction SilentlyContinue` or `unset OPENROUTER_MANAGEMENT_KEY`), using an `OPENROUTER_API_KEY` whose `limit` and `limit_remaining` are `null`:
   ```powershell
   python -I -B .agents/skills/orchestrator/scripts/orchestrator.py run <id>
   ```
   Expected: `status: paused_budget`, `budget_pause.reason: "no_key_limit"`, `credits_warning.code: "management_key_missing"`, a message advising to set `OPENROUTER_MANAGEMENT_KEY` or configure a key limit, and `attempt: 0`.

## Testing without paid requests

From the distribution root, run `python -B tests/test_runtime.py`, then `python -B tests/cli_loopback.py`. The latter requires access to `127.0.0.1` and a working sandbox. It uses a dummy key, its own HTTP server, and the real CLI. It checks the exact ID, effort, absence of the key from tool environments, command execution, the response, isolation of the source project, and acceptance.

For a live check, open a separate test project containing `README.md`. Select an exact ID with the `:free` suffix and tool support. First check it without generation in PowerShell:

```powershell
'{"model":"recursive/flint-v1.1:free"}' | python -I -B .agents/skills/orchestrator/scripts/orchestrator.py check
```

If effort levels are available, add one of them. Then invoke the skill in Codex, replacing the ID if necessary:

```text
$orchestrator provider=openrouter model=recursive/flint-v1.1:free iterations=1 -- Read README.md and create only a three-line SUMMARY.md. Verify the line count.
```

Compare the diff, the log, and OpenRouter activity. Verify the exact model and check for charges. If the call fails, stop without substituting a paid ID. To compare the built-in executor, repeat the task in a fresh copy with `$orchestrator luna` and check the child session’s parameters in the client.

## Errors

For `network`, the `detail` field reports the source (`catalog`, `relay`, or `cli`) and reason (`dns`, `timeout`, `refused`, `disconnected`, `tls`, or `request_failed`). For the CLI, it also reports the exit code and `partial`: whether any tool activity or model response occurred. These details are also available in `interruption_detail` from `status ID`. Neither exception text nor raw CLI output is saved. Inspect the [saved work](usage.md) before retrying.

For `invalid_key`, check the environment variable; for `quota`, check the available limits; for `model_unavailable` or `tools_unavailable`, check the catalog. For `incompatible`, verify Responses and CLI feature support. For `rate_limit`, `overloaded`, and transient network failures, up to two delayed retries are allowed, taking `Retry-After` into account when available. There is no automatic retry after tool actions or changes to the working copy. A run times out after 3,600 seconds by default; change it with `run ID --timeout 900`. Ctrl+C terminates the process and preserves available progress. Forcibly terminating the controller itself can leave a lock; check its status before running again.

For `invalid_report`, `invalid_checklist`, `outside_scope`, `project_changed`, and `review_changed`, inspect the plan, saved snapshot, and project changes before resuming. Do not automatically copy back a rejected snapshot. For `sandbox` errors, check [Windows MXC support](https://learn.chatgpt.com/docs/windows/windows-sandbox). The script does not fall back to weaker isolation.

## Changes in 0.2.1

The executor may add explanatory text and a Markdown code fence around a single report object. A missing matching object or multiple reports produce `invalid_report`. If changes were expected, an empty diff blocks acceptance. For analysis or verification without edits, specify an empty `scope`. Cross-check metrics against results, especially for compound commands.

On Windows, the active Python and specified tool directories are added to the `PATH` for commands. For a standard PlatformIO installation with `penv` and `platforms`, specify its root with `--tool-dir`. Read access covers `penv`, `python3`, `packages`, and `platforms`. Write mode additionally permits `packages.lock` and `platforms.lock`. Local PlatformIO data goes in `.pio/core` inside the temporary copy. SDKs and libraries must already be installed. To reproduce the check on Windows, set `TEST_PIO_ROOT` to the path to such an SDK and run `python -B tests/cli_loopback.py`. Using only the local test server, the test checks Python, builds `genericCH32V003F4P6`, and checks that `firmware.bin` exists.

In a Windows 11 test, the installed `xtensa-esp32-elf-g++.exe` failed to start inside MXC because of a DLL relocation error. A control build of `esp32dev` on the host passed. Building inside MXC requires a compatible compiler. If you see `windows_executable_incompatible`, try the compiler with `--version` in the same environment. Do not disable isolation.
