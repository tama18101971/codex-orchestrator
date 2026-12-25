# Preview and import a PlanBundle

[Русская версия](ru/planbundle.md)

A PlanBundle describes **what** a project should deliver. A preview shows exactly how the controller would turn it into stages. Import creates a ready run only after separate confirmation; it does not dispatch a worker, contact a model, or pay for a request. Ordinary `init` and `plan=` resume are unchanged. `plan=` accepts a saved **run plan**, not a bundle.

## Try a two-stage example

From a source checkout, copy [the example bundle](../tests/fixtures/planbundle-v1.json) to `.codex-orchestrator/planning/line-count/1/bundle.json` in a temporary project with the skill installed. Always run the controller from that project. A revision number is a positive integer; a later revision gets a new directory. `bundle.json` is authoritative, not a Markdown projection or the chat transcript.

1. Choose the provider and model separately from the bundle. Save this JSON as `preview.json`; replace the example model with the one you actually want before import.
```json
{"plan_id":"line-count","revision":1,"execution":{"provider":"openai","model":"example-model"}}
```
2. In PowerShell, preview it:
```powershell
$runner = ".agents/skills/orchestrator/scripts/orchestrator.py"
Get-Content -Raw -Encoding utf8 preview.json | python -B $runner bundle-preview
```
In Bash, use `python3 -B .agents/skills/orchestrator/scripts/orchestrator.py bundle-preview < preview.json`. Preview does not create run files or alter the bundle. Read the `init` stages and limitations. The `content_approval` triplet identifies only the planner's revision. The separate `execution` object shows effective provider, model, effort, iteration limit, and any endpoint and budget (reserve, polling interval, grace). Paid OpenRouter models include the default `0.50` USD reserve in `execution.budget` and `execution_sha256` (`:free` without explicit `reserve_usd` and `openai` omit `budget`). An absent endpoint means no pin; an absent budget means no reserve guard. Because `budget` is part of `execution_sha256`, any bundle approval generated before this change requires a fresh `bundle-preview` and approval; re-importing a pre-change paid OpenRouter bundle with the fresh approval and default reserve succeeds idempotently without creating a second run.
3. Present the user with the exact plan ID, revision, digest, requirements, scope, checks and selected execution settings. Obtain explicit confirmation to import **that revision with those execution settings**. A returned approval object is a template, not consent. Do not copy it automatically. After confirmation, copy `preview.json` to `import.json` and add a top-level `approval` object from the preview, including all four fields: `plan_id`, `revision`, `sha256`, and `execution_sha256`. Do not use the planner's handoff receipt here. A changed effective setting invalidates this confirmation even before the first import. Preview again and ask for confirmation of the change.
4. Send `import.json` to `bundle-import` instead of `bundle-preview`. A successful import returns the run `id`, its generated `plan` path for multi-stage runs, `imported`, and `plan_bundle` source metadata. An identical repeat returns the same ID. Ask separately before starting the run. Neither preview nor import calls the provider or validates model availability online.

## Version 1 fields

The top-level object contains `schema_version: 1`, `plan_id`, `revision`, `project_type` (`software`, `site`, or `graphics`), `goal`, `out_of_scope` (strings), `requirements` and `decisions` (objects with `id` and `text`), `blocking_questions` (strings), and ordered `stages`. Unknown fields are rejected; an `approved` field has no authority. IDs use lowercase letters, digits, underscores, and hyphens, beginning with a letter. Keep IDs stable across revisions.

Each stage has `id`, `title`, nonempty `tasks`, `depends_on`, `requirement_ids`, relative writable `scope`, and nonempty `criteria`. A dependency must refer to an earlier stage. Every requirement must be covered, and no blocking question may remain. Each criterion has a unique `id`, a `type`, and a concrete `evidence` description. Paths stay inside the project, do not traverse links or private controller paths, and follow the runner's file or trailing-slash directory convention.

- `review`: carry the evidence into the normal host review checklist. This is a review obligation, not an automated proof.
- `automatic`: specify `kind` as `build`, `tests`, or `other`; maps to the runtime's required checks where supported (OpenRouter). No shell command is loaded from plan prose.
- A mandatory `manual`, `artifact`, or `approval` gate or required `visual_review` is rejected if the current runner cannot enforce it. Do not relabel an unmet gate to make a plan importable.
- For site/graphics stages, declare expected `artifacts` in writable scope and explicitly state whether `visual_review` is required. A declared output is not independent proof it was accepted.

The identity digest is SHA-256 over canonical UTF-8 JSON (sorted keys, compact separators, Unicode preserved). Whitespace changes do not create a new revision. Changed content under a previously imported ID/revision is rejected, as is a conflicting execution selection. Publish a new revision and preview it again instead of editing the receipt. Receipts under `.codex-orchestrator/imports/` bind a revision to one run in this repository; a busy project may be retried after its existing operation finishes. If `project_busy` persists after an interruption, see [lock recovery](troubleshooting.md); never automatically delete a lock.

Content validation (`planbundle.validate(root, bundle)`) is separate from checking the selected execution capabilities (`adapt`). For example, a site specification may legitimately require visual acceptance. The current adapter refuses preview and import when it cannot enforce this criterion; keep the requirement in the specification rather than weakening it to obtain a run.
