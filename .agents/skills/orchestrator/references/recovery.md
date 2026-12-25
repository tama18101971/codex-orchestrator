# Recovery, locks, interruptions, and transactions

Read this guide when a run stops with `interrupted`, `blocked`, `paused_budget`, `project_busy`, `controller_exited`, `accept_pending`, or `project_changed`, when refreshing the base snapshot (`refresh-base`), or when recovering legacy `plan=` / `delegated` runs.

## Safety and consent rules

- **Locks:** Never automatically remove `.codex-orchestrator.lock/` when owner absence cannot be proven reliably.
- **Accept rollback (`accept ID --abort`):** Run `accept ID --abort` **only when the user explicitly requests rollback**.
- **Native out-of-scope edits (`acknowledge-outside ID`):** Never call `acknowledge-outside` on your own for executor violations. Run it only when the user explicitly confirms those files were their intentional edits, or (with `paths: []`) after the user has already reverted those outside-scope changes.
- **Paid retries:** After `interrupted` (including `timeout` and `outside_scope`) or `paused_budget`, do not automatically repeat a paid run.

## Lock contention and `controller_exited`

When `project_busy` or `controller_exited` occurs, inspect `.codex-orchestrator.lock/` and owner metadata in `.codex-orchestrator/lock.json` (`pid`, `started_at`), plus saved state/snapshot files before taking recovery actions. Only if you have reliably verified that no controller, installer, or uninstaller process owns the lock may the user/operator remove the empty `.codex-orchestrator.lock` directory (never `.codex-orchestrator/`).

## `accept-tx.json` transaction recovery and `accept ID --abort`

`accept ID` records an `accept-tx.json` transaction journal (modeled on `plan-update.json`) before transferring external executor files, writing `state.json`, and updating the Markdown plan.

1. If `accept` is interrupted, `status ID` reports `accept_pending: true` and `accept_transaction` (containing `conflicting_paths` and `hint`) without repairing anything; all other mutating actions refuse with `accept_pending` listing the same details.
2. **Finish acceptance (`accept ID`):** Repeat `accept ID` to finish safely:
   - If `state.json` already equals `new_state`, acceptance has already committed: project files are never rechecked or overwritten (preserving post-accept edits), and recovery only finishes the plan update and removes `accept-tx.json`.
   - If `state.json` still equals `old_state` and any project file matches neither `base` nor `work`, recovery stops with `project_changed`, listing `conflicting_paths` and hinting both `accept ID` (after resolving conflicts) and `accept ID --abort`. Never overwrite conflicting files.
3. **Cancel interrupted acceptance (`accept ID --abort`, ONLY when user explicitly requests rollback):**
   - Reverts only files still equal to `work` back to `base`, leaves foreign edits untouched, removes `accept-tx.json`, keeps the stage in `review`, and reports `reverted_paths`, `already_base_paths`, and `conflicting_paths`.
   - If `--abort` is interrupted mid-rollback, `accept-tx.json` marks `aborting: true` so normal `accept ID` refuses with `accept_pending` until repeating `accept ID --abort` finishes rollback.
   - If `state.json` already equals `new_state`, `accept ID --abort` refuses with `accept_already_committed`.
   - After rollback completes (and any conflicts are resolved), both `refresh-base` and a fresh `accept` work normally.

## Interrupted and blocked OpenRouter runs

On interruption, compare `attempt` and `interim_report` from `status` to `interim-ATTEMPT_NUMBER.json` next to `progress.json`. It combines check marks, paths, and `WORKER-REPORT.md` notes. Check them against the diff: notes can be incomplete or from a previous attempt and do not prove checks passed.

- **`invalid_progress`:** Inspect `interruption_detail`; `received_done` holds the numeric portion of the final response and `saved_done` holds persisted check marks. Use `review ID` to inspect the preserved snapshot and `diff ID` to review changes.
- **`invalid_checklist` / `excluded_write`:** On `blocked`, inspect `report.issues`, `missing_done`, and `executor_report`. `invalid_checklist` preserves the working snapshot and falls back to `last_checklist()`. Non-cache/non-artifact excluded files in `scope` (`excluded_write`) are preserved under `excluded-<attempt>/` and never transferred to the project. Check `report.ignored_writes` for caches/tool dirs/Git-ignored writes.
- **`outside_scope` (OpenRouter work copy):** Inspect paths in detail and resolve violations only in `work` while preserving others' edits. Note Git-ignored new artifacts (`changes.ignored_artifacts`) are excluded automatically. If findings are known, send `fix ID` with feedback immediately (the correction limit still applies; the next run receives the copy and feedback).
- **`snapshot_warning` / `snapshot_io`:** On `snapshot_warning`, use the returned `work_path` (or `status.work_path`) for `diff` and host checks — it identifies the preserved snapshot even if its directory is still named `candidate-*`. On `snapshot_io`, inspect `operation` and the OS error code in `interruption_detail`.
- **Snapshot recovery via `review ID`:** Call `review ID` to recalculate changes locally and check the original project and `scope`. Writable stages require a nonempty in-scope diff; an interrupted read-only stage may have an empty diff and requires `verify` before acceptance. An `interrupted` report marked `unverified` is not proof of completion. Independently verify all stage items, architecture rules, and checks against the current copy; run pytest with `-p no:cacheprovider`. If the copy is missing (`no_snapshot`), determine why before rerunning.
- **When blocked due to missing environment/SDK (`verify` vs `fix`):** Use `fix` for genuine implementation defects. If an otherwise complete implementation stopped because an environment, SDK, or dependency was unavailable in isolation, verify locally with [host-checks.md](host-checks.md) (`host-check` and `verify ID`), which is also available from `review` when the executor skipped a check. For `interrupted`, obtain the snapshot with `review ID` first.

## Native (`provider=openai`) `outside_scope` and `delegated` recovery

- **On `blocked` with `outside_scope`:** `orchestrator.py` does not revert files. Do **not** call `acknowledge-outside ID` autonomously to excuse executor mistakes.
  - If the user confirms those files were intentional user edits, run `acknowledge-outside ID` with `{"paths": [...], "reason": "..."}` matching `report.outside_scope` verbatim (`outside_scope_mismatch` otherwise).
  - If the user reverted those outside-scope files back to baseline (or removed untracked outside-scope files) so no unacknowledged outside-scope edits remain, run `acknowledge-outside ID` with `{"paths": [], "reason": "..."}`. This clears `outside_scope` and exits `blocked` without spending a correction (even when `corrections == iterations`).
  - If other issues remain (`missing_done`, `failed_tests`, `failed_build`), the stage stays `blocked` on those issues for review/fix handling; if none remain, status becomes `review`.
- **On `delegated` status at resume:** Do not launch a second native agent blindly; obtain the report from the already-launched agent or reconstruct `report ID` from independently verified files.

## Refreshing base in `awaiting_verify` or `review` (`refresh-base ID`)

If a separately authorized edit modifies the host project during `awaiting_verify` or `review` (OpenRouter only), call `refresh-base ID` with `{"digest": "<changes.digest>", "paths": [...], "reason": "..."}` on stdin.

- It validates that changed project files (ignoring Git-ignored artifacts) match `paths` without overlapping executor-modified files (`base_refresh_overlap`), and ignores subsequent Git-ignored artifacts without causing `review_changed`.
- Refreshing invalidates and archives any prior `local_verification`, `verify_report`, and `host_log` into `previous_reviews` and `past_host_logs`.
- When called from `review`, if `required_checks` exist, `status` returns to `awaiting_verify` (updating the Markdown plan for multi-stage runs); on stages without `required_checks`, `status` stays `review`.
- Repeat all required checks on the new `changes.digest`, run `verify ID`, and then `accept ID`.

## Legacy `plan=` and `paused_budget` reminders

- For legacy `plan=` continuations, compare `status PATH` with the Markdown plan (zero-based `stage` in JSON) and confirm with the user before resuming another person's or changed task.
- When passing `endpoint` or `iterations` via `resume ID` JSON (`{"endpoint":"stepfun/fp8","iterations":4}`), pass only the explicitly requested settings; validation runs before writing `state.json`. Skip `resume` with no options unless returning from `paused_budget`, where explicit `resume` rechecks the API key limit, account credits (`GET /api/v1/credits`), and workspace before resuming.
- On `paused_budget`, inspect `budget_pause.source`, `limit_source`, `error_reason`, `remaining_usd`, `reserve_usd`, `message`, and `credits_warning`. For `no_key_limit`, set an account-level `OPENROUTER_MANAGEMENT_KEY` (session-only, not `setx`) or configure a spend limit on `OPENROUTER_API_KEY`. For `weight_exceeds_budget`, reduce the request size (prompt/`max_tokens`) or add credits even if the account balance is positive.
- If a stage ended as `interrupted` with `openrouter_in_flight_budget` (not `paused_budget`), wait for concurrent or recently settled requests to clear before retrying; no budget pause was latched.
