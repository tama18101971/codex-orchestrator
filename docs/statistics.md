# Measuring usage and verifying savings

[Русская версия](ru/statistics.md)

Version 0.1.0 did not log execution. New versions append one UTF-8 JSON record per line to `.codex-orchestrator/stats/usage.jsonl` without rewriting old records. The same `id` links the stages of a task. Group reports by `id`, `role`, and `provider`. Track the main model (`orchestrator/openai`), built-in executor (`executor/openai`), and external executor (`executor/openrouter`) separately.

| Fields | Interpretation |
| --- | --- |
| `model`, `effort`, `confirmed_model`, `confirmed_effort` | Requested settings and, separately, settings confirmed by available metadata. |
| `stage`, `task_type`, `timestamp` | One-based stage number, task type, and time of the entry in UTC. |
| `skill_version`, `timeout_s` | Orchestrator version at executor launch and OpenRouter time limit in seconds. |
| `launches`, `calls`, `retries`, `corrections` | Launches, known model calls, transport retries, and the correction number within the stage. |
| `input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_output_tokens` | Counts from telemetry. Do not add a breakdown to a total that already includes it. |
| `provider_seconds` | Total duration of requests through the local relay for a pinned endpoint, including network time and reading the stream. A direct connection reports `null`. |
| `command_seconds`, `timed_commands` | Sum of the intervals between receipt of paired CLI command-start and command-completion events, and the number of such pairs. Intervals can overlap. |
| `http_status`, `cli_diagnostic` | Last relay HTTP status or status from CLI diagnostics, if available. The diagnostic includes a category, exit code, and message from a fixed vocabulary, not raw stderr. |
| `cost`, `seconds` | OpenRouter request cost in USD, if available, and elapsed run time in seconds. |
| `exit_code`, `result`, `build`, `tests` | Process exit code, attempt result, build status, and test status. |
| `files`, `added`, `removed` | Diff relative to the beginning of the stage. For successive corrections, use the latest state. |

`null` means “not available.” If Codex CLI substitutes zero for an optional token breakdown, the script conservatively records `null`. The client may omit cost, the number of calls, or the actual model. Run time and launch count are measured independently. For the built-in agent and main model, `report` and `record` capture metrics that the client makes available. Do not use a model’s self-report to confirm its settings, or present the sum of incomplete numeric fields as total usage. The `review` status means the result is ready for review, not that it has been accepted. Check the history in `state.json` for final acceptance.

## Comparing modes on a C11 task

You need Python 3.11 or later and `gcc`. From the distribution directory, run `python tests/benchmark.py prepare ../interval-01`, specifying a new directory. This prepares four identical projects containing `TASK.md`, a timer-overflow bug, and tests. Save the reported `revision` hash. Install the same skill version in all four projects. Start a fresh session for each mode and use the same main model, effort, environment, and criteria where the models permit. Copy exactly the same task from `TASK.md`.

| Mode | How to run it |
| --- | --- |
| A | No skill command and no delegation. |
| B | `$orchestrator provider=openai model=sol --` followed by the task text. |
| C | `$orchestrator provider=openrouter model=<exact-free-ID:free> --` followed by the task text. |
| D | Only when a paid experiment has been explicitly requested: use the same command with the selected paid ID. |

Preparation does not call any models. Before each run, record the time and the Plus usage indicator available in the client. Avoid concurrent tasks and runs that cross a usage-window reset. Record the readings again after completion. For each project, inspect the diff and run `python tests/benchmark.py verify ../interval-01/A`, substituting the mode letter. Check that only `interval.c` changed and that the solution does not use 64-bit arithmetic. Score quality out of three: one point each for respecting the scope of edits, meeting the arithmetic restriction, and passing the tests.

Use `experiment` to record one row per role. Run it from the same directory to keep the series together. Here is a PowerShell example for the main model; replace `null` with real values where available.

```powershell
'{"id":"interval-01","mode":"A","revision":"<hash>","role":"orchestrator","provider":"openai","model":null,"seconds":null,"build":null,"tests":null,"corrections":null,"quality":null,"plus_usage":null}' | python -I -B .agents/skills/orchestrator/scripts/orchestrator.py experiment
```

Results go to `.codex-orchestrator/stats/experiments.jsonl`. Record all Plus readings in the same unit: for example, percentage points in the same usage window. For an external model, record `cost` separately using available OpenRouter data. Repeat the series several times, varying the order of the modes, and compare median time, quality, corrections, and usage at the same success rate. The percentage reduction in usage is `100 × (A − X) / A` for a positive baseline A. If only main-model tokens are available, this estimates token reduction, not Plus savings. Plus usage requires separate readings from the client. OpenRouter tokens do not count as subscription usage. Report “N/A” if the readings are too imprecise.

## OpenRouter routing

Since 0.3.0, `endpoint` holds the requested OpenRouter tag. When a tag is selected, `catalog_provider` and `catalog_quantization` come from the model catalog. `routed_requests` counts HTTP responses received; `routed_ok` counts HTTP 200 responses. A single CLI launch can make multiple requests. Neither counter confirms the actual provider or successful completion of the stream. Cross-check the corresponding generation records in OpenRouter.

`provider_confirmations` counts matches between the provider name and OpenRouter metadata in `response.completed` events. When all successful HTTP responses have matching confirmations, the log includes `confirmed_provider`. Without this metadata, the actual provider remains unconfirmed. These events do not separately confirm quantization.

## Verifying the readings

Since 0.2.2, `catalog_model` and `catalog_efforts` record what the catalog check found. `confirmed_model` and `confirmed_effort` remain empty unless actual execution was confirmed. For an interrupted attempt with `outside_scope`, the log lists the scope violations.

In OpenRouter mode the controller reads `usage` from `GET /api/v1/key` before and after the run. `key_usage_delta_usd` is the difference for the *entire key*. The separate `cost` field holds the cost returned by the CLI, if any. Concurrent spending and reporting delays can skew the difference. Even a zero change immediately after the run does not prove that the run was free. If readings are unavailable or decrease, the delta is `null`. To cross-check once the readings have updated, run `python -I -B .agents/skills/orchestrator/scripts/orchestrator.py usage`. This displays only cumulative spend, does not print the key, and makes no generation request. For the key’s configured cap and remaining allowance instead, invoke [`$openrouter-key-balance`](openrouter.md#check-a-keys-remaining-limit).

`commands` counts completed CLI commands; `successful_commands` counts those that exited with code zero. In `run` metrics and the log, `check_results` gives individual results for recognized builds and tests. `command_index` is the one-based index among completed commands, and `tool` identifies the tool. The log stores check metadata. For the full command, see the executor’s report.

`build_evidence` and `test_evidence` support a claim of `passed` only if the latest results for all recognized commands of that type are successful. Rerunning the same command leaves the earlier record in place with `superseded_by` set. A different successful command is recorded separately. If only a combined exit code for a command chain is available, or if the exit code is unknown, the status is `unverified`. Use separate tool calls for separate checks. Paths to `python.exe` and `pytest.exe` are supported, including PowerShell invocation with `&`.

In PowerShell, set environment variables before the check. Make the check the last command, or immediately propagate its exit code with `exit $LASTEXITCODE`. `exit_code` records the code the CLI returned for that check. For an ambiguous invocation, `exit_code` stays empty and `command_exit_code` reports the result of the entire command.

An unsupported claim of `passed` is downgraded to `unverified`. The reasons are available in `report.check_diagnostics` from `run` and `status ID`, and in the log’s `check_diagnostics` field. Each `tests` or `build` entry contains a list of reasons.

| Reason | What to check |
| --- | --- |
| `no_completed_commands` | The CLI did not report any completed commands. |
| `no_matching_command` | Commands were reported, but the relevant check was not recognized. In `metrics.command_diagnostics`, `ambiguous_shell_arguments` identifies the index of a command whose shell arguments could not be parsed. |
| `unresolved_executable` | The executable path is computed at run time. Specify it explicitly. |
| `combined_command` | Multiple checks, a pipeline, or another command after the check. Run the check separately. |
| `missing_exit_code` | The CLI did not report an integer exit code. |
| `nonzero_exit`, `failure_in_output` | Check the exit code and error messages. |
| `windows_msys_access_denied`, `windows_executable_incompatible` | Check access to Git Bash or the executable’s compatibility with Windows, respectively. |

After a timeout, the log includes any available events for completed commands; use these to decide which checks to rerun. Accepting an interrupted stage requires independent review. To check the installed script version, run `python -I -B .agents/skills/orchestrator/scripts/orchestrator.py --version`. Updating preserves previous log entries.

## Current OpenRouter attempt

In `progress.json`, `updated_at` is the time of the last write. `summary_updated_at` is when the script first saw a new version of the report text. Resaving the same text or carrying it forward to the next attempt does not advance this timestamp. It is empty until the first note.

`phase` can be `catalog`, `cli`, `provider`, `command`, `retry_wait`, or `finished`. `last_cli_event_at` records the last JSONL event. For a pinned route, `last_request_at` records the start of the latest request and `last_response_at` the most recent incoming stream activity. `routed_requests` counts HTTP responses received, `routed_ok` counts HTTP 200 responses, and `provider_confirmations` counts provider confirmations. `provider_seconds` sums completed request intervals. With a direct connection and no relay, these relay metrics are unavailable. `command_seconds` and `timed_commands` refer to completed pairs of command events. A lack of recent events does not by itself establish the cause of a delay.

`command_failures` groups completed commands with nonzero or missing exit codes, including failed attempts before a successful retry. One diagnostic category is selected for each command based on output patterns, exit code, and check type. Treat it as a clue. Statistics do not include raw messages or command text.

### Diagnostics since 0.10.0

In `progress.json` and the interim report, `cli_started` indicates that the process was created. For a pinned route, `provider_request_started` indicates that the relay started its first request. With a direct connection the request start is unknown. The interim report’s `activity` retains technical counters even when there are no notes.

For the relay, `requests_started` counts requests started. `responses_completed` counts HTTP 200 responses with a `response.completed` event; `responses_failed` counts other HTTP statuses; `responses_interrupted` counts requests that received no headers and interrupted HTTP 200 streams. `confirmation_coverage` compares confirmations, completed streams, and HTTP 200 responses. If only some responses have confirmations, do not attribute the others to the same provider. `relay_error` gives the `request_index`, `phase`, `reason`, and `http_status` of a specific request. The status is empty before headers arrive. `last_ok_status` refers to the last HTTP 200 response. The local relay can return a different status to the CLI than it received from the provider. Check `cli_diagnostic` separately. An overall `timeout` appears in `result`. `provider_seconds` includes the unfinished interval up to relay shutdown. Total command time can overlap request time.

`summary_age_s` measures the age of the note’s *content*. With a one-hour time limit, `checkpoint_overdue` appears after 90 seconds without a new note and `checkpoint_stale` after 300 seconds without an update. The check runs when a snapshot is saved. For short runs the thresholds are capped at one fifth of the time limit. An unreadable or oversized note, or one containing a key, is marked `checkpoint_invalid`. The last safe note and available checkmarks are retained. The time reserved for wrapping up is 10% of the limit, bounded to 1–300 seconds. The executor gets UTC deadlines. On a pinned route the relay adds reminders to subsequent requests. A pending response may run past the limit. With `partial_work`, the stage stays `blocked` pending independent verification or correction.

`repeated_commands` counts exact command repeats; `max_consecutive_repeats` gives the length of the longest run. Five identical calls in a row flag `possible_command_loop`. This is a reason to check progress. `shell_shapes` describes the shape of ambiguous arguments without exposing their text.

For `invalid_progress`, `status` and `progress.json` retain `interruption_detail`. The `usage.jsonl` log includes `result` and `detail`. `position` identifies the first mismatch, `expected` gives the expected item number, and `saved_done` contains the saved checkmarks. `received_done` includes up to 32 entries: small integers are preserved and other values replaced with `null`. `received_count` records the length of the original list. If the supplied value was not a list, `reason` is `expected_list`. The snapshot remains available for independent inspection through `review`.
