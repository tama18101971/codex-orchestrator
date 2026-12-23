# OpenRouter host verification and check diagnostics

Read this guide **before** running `plan-checks`, `pytest-plugins`, `host-check`, or `verify` on OpenRouter stages (`awaiting_verify`, `review`, `blocked`), or when diagnosing unverified/flaky checks.

## Consent rule before unsandboxed host execution

**Never run untrusted executor changes outside the sandbox without explicit user consent.**

- Always prefer sandboxed `host-check ID --run` first.
- Manual `host-check` `start`/`finish` events and manual `verify` `checks` without a passing sandboxed `host-check --run` record require explicit user consent and `unsandboxed: true` (otherwise the controller refuses with `host_check_consent_required`); the controller marks those results `self_reported: true` and `unsandboxed: true`.

## Stage states and Qt preflight

Distinguish the overall `attempt` from `stage_attempt` within the stage. `awaiting_verify` means the implementation is ready for independent review and mandatory host checks. `verify` is still required before `accept`. Return genuine implementation defects via `fix ID`. Always read `pending_verify` in `status`: even at `review`, each key needs a passing command with the same `id` and required `kind` in the `checks` of one `verify` for the current `changes.digest`, e.g. `{"id":"G.full","kind":"tests","command":"…","exit_code":0,"summary":"1239 passed"}`. Ensure `pending_verify` is empty before `accept`. Run `status` and `diff` sequentially.

Before constructing a Qt pytest command, run `python -I -B .agents/skills/orchestrator/scripts/orchestrator.py pytest-plugins` with the intended environment's interpreter on the host. Check `pytestqt_registered`, `autoload`, `PYTEST_ADDOPTS`, and project `addopts`. With `autoload`, do not add `-p pytestqt.plugin`. Use `plugin_args` only if the plugin is neither specified nor disabled. If `pytest-qt` is missing, report that environment limitation.

## Sandboxed host-check (`host-check ID --run`)

For each required `id`, first run:

```json
{"id":"G.full","digest":"<changes.digest>"}
```

passed on stdin to `host-check ID --run` (plus `retry_reason` on repeat). The controller executes only an approved command from `host_commands` (set at `init` or via `plan-checks ID`; see [openrouter.md](openrouter.md)) inside `codex sandbox` with network disabled, no `OPENROUTER_API_KEY`, and a disposable copy of `work` so build/test artifacts cannot change `changes.digest`.

- **Windows PowerShell AST restriction:** a `host_commands` entry for `host-check --run` may contain only assignments (such as `$env:X='1'`) followed by a single pipeline; multi-statement chains, loops, `if`, and `try` are rejected before launch with `unsupported_compound_powershell` (split multi-step checks into separate `host_commands` keys).
- **Unix shell behavior:** `pipefail` is enabled when supported by `/bin/sh`; on minimal POSIX shells without `pipefail` (such as `dash`), avoid piping check output so failures inside a pipeline are not masked.
- **`--tool-dir` and `environments` isolation:** Pass explicit `--tool-dir` entries for required dependencies. Cargo homes expose only `bin`, `registry`, and `git` read-only without credentials or `config`. PlatformIO keeps `penv`/`python3`/`packages`/`platforms` read-only with write only to `packages.lock`/`platforms.lock` and a temporary `PLATFORMIO_CORE_DIR`. An explicitly passed `node_modules` directory is safely copied without following escaping symlinks (`node_modules_link_cycle` / `unsafe_node_modules_link` on unsafe trees). Interpreters from `environments` receive read-only access only.
- **On sandbox unavailability:** The controller records the actual exit code and wall-clock time. If isolation is unavailable (`codex_binary_required`, `sandbox_unavailable`, `host_command_required`, or incompatible toolchain), stop, show the exact reason and command to the user, and ask for explicit user consent before running anything outside the sandbox.

## Manual `host-check` fallback (only after explicit user consent)

For backward compatibility, manual `start`/`finish` events are accepted on stdin to `host-check ID` **ONLY** with `unsandboxed: true` after explicit user consent (and the controller marks those results `self_reported: true` and `unsandboxed: true`). Transitioning from a failed `host-check --run` (including `sandbox_unavailable` or `host_command_required`) to a manual host run requires `retry_reason` and preserves both attempts in history. Do not include secrets, private paths, or full logs.

```json
{"event":"start","digest":"<changes.digest>","id":"G.full","command":"python -m pytest -q","unsandboxed":true}
```

```json
{"event":"finish","digest":"<changes.digest>","id":"G.full","exit_code":0,"summary":"1256 passed, 12 warnings","passed":1256,"warnings":12,"warning_categories":{"Qt":12}}
```

Rules for recording counts, failures, and splits:

- For a single run, pass known `passed`, `failed`, `errors`, `skipped`, and `deselected` counts, and include full collection size (`collected`) when known. After `collection_error`, confirm the failed run was saved. If a successful `finish` was rejected, inspect `host_progress.current.unvalidated_finish` and submit corrected data against the same `start`.
- Record unsuccessful attempts too. For a native crash specify `native_crash=true` and the actual nonzero `exit_code`. A repeated `start` requires `retry_reason`; do not retry until a chance success. Inspect `host_progress.current`, `completed`, `remaining`, `results`, and `runs` in `status`. Consider `flaky`, `native_crash`, `requires_attention`, `warning_delta`, and warning categories before acceptance, and report instability even after a successful retry.
- If a test passes alone and fails in the full suite, reproduce the smallest pair in its original and reverse order in separate processes. Check shared fixtures, state cleanup, background tasks, and Qt event-loop shutdown. Verify the fix in the original order and with the full suite. Do not mask failures by reordering or excluding tests.
- If the procedure allows a full run in parts, retain the failed run and justify the split. Keep the original `command` in `start` and add `part_commands` in execution order. In `finish`, set `collected` for the whole collection and list `parts` in the same order; for each part provide `command`, `exit_code`, `passed`, `failed`, `skipped`, and `deselected` (including zeros). Compare test IDs to one unified collection to rule out omissions and duplicates. The script checks commands, exit codes, and total counts. Report limitations of a single-process run.

## Local verification (`verify ID`) and independent review

1. Check the diff and every stage item. Save `changes.digest` from `status ID` before starting verification.
2. Run each required check first via `host-check ID --run` (with approved `host_commands` and explicit `--tool-dir`), or — **only after explicit user consent** — record manual `host-check` results with `unsandboxed: true`. If all required commands have been recorded in `host_log`, pass `"checks":["recorded"]` in `verify ID`.
3. Pass JSON on stdin to `verify ID` using the exact `digest` from `status`, why local verification was needed (`reason`), `report`, and `checks`. `done` includes all verified items. Use `skipped` only for checks the stage does not require. For every passed `build` or `tests` result, provide at least one command of the corresponding `kind` (`other` for lint/other checks). Manual `checks` entries without a passing sandboxed `host-check --run` record require `unsandboxed: true` (after explicit user consent).

```json
{"digest":"<changes.digest>","reason":"Pytest environment unavailable in isolation.","report":{"status":"done","done":[1,2],"summary":"Both items checked against the diff. No build required.","build":"skipped","tests":"passed"},"checks":[{"kind":"tests","command":"python -m pytest -q -p no:cacheprovider","exit_code":0,"summary":"193 passed"}]}
```

Check `report.local_verification` in the response, then run `accept ID` (which returns `verify_report` and `transferred_paths`). The script saves the local report and the original `executor_report` in stage history. `verify` does not launch a model or consume a correction. If a required check fails, resolve the cause and rerun it; use `fix` for implementation defects. Do not pass secrets in `command` or `summary`, or edit `state.json` or the plan manually. Older reports without structured results support `review ID --independent` (report JSON on stdin).

If a separately authorized edit modifies the original host project during `awaiting_verify` or `review`, read [recovery.md](recovery.md) and call `refresh-base ID`.

## Verification and command diagnostics

- For `unverified`, inspect `report.check_diagnostics` in `run` or `status ID`. If no command completed (`no_completed_commands`) or the required check did not match (`no_matching_command`), compare `metrics.command_diagnostics` against the report.
- In PowerShell, specify the absolute path explicitly, e.g. `& 'C:/venv/Scripts/python.exe' -B -m pytest -q`. An aggregate `command_exit_code` for a compound command (`combined_command`) does not verify its individual checks. After a timeout, completed command results remain in the log if the CLI emitted the events in time. For older runs, check `skill_version` and `timeout_s` in their metrics.
- Match `metrics.check_results` to OpenRouter report commands in execution order, checking requirements and the diff. Each item represents a separate check; `superseded_by` points to a retry of the same command. With a mix of successful and failed runs, preserve confirmed results and repeat required checks that still lack an exit code or failed.
- For `msys` / `windows_msys_access_denied`, use the command number in `metrics` and repeat the affected check in the current work copy using a host environment where Git Bash runs (after explicit user consent if unsandboxed).
- If a check command is unrecognized, request a recognizable equivalent or independently verify it.
