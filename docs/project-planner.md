# Plan a project before starting work

[Русская версия](ru/project-planner.md)

Use `$project-planner` in the repository where the project will live. It helps you choose a concept, write a first-version specification, and divide it into stages that someone can actually verify. The interview and its saved revisions are local to that repository. It does not start an executor, check a key, or publish anything. For an already-defined fix, keep using `$orchestrator` directly.

## From idea to approved revision

1. **Start with the outcome.** For example: `$project-planner Plan a small CLI that counts lines piped to it.` The planner checks relevant project files first. It asks about decisions that change the result, offers a recommendation where useful, and records the reason for each choice. Confirmed choices, reversible assumptions and open questions stay distinct.
2. **Pause or return later.** Open a new chat at the same project root and ask the planner to continue. You don't need an ID when there is one candidate. If there are several, choose by title. Projects in different repositories have separate drafts.
3. **Review what would be handed off.** Check the goal, exclusions, assumptions, ordered stages, writable paths and acceptance evidence. The review identifies an exact plan ID, revision and digest. Fix a blocker or request a revision rather than approving a plan that cannot meet your requirements.
4. **Approve only the displayed revision.** Tell the planner to approve it after reviewing it. Approval saves a local snapshot. Edits cannot silently change what you approved. Private interview reasoning is not automatically sent to the executor; check the shared decisions included in the bundle.
5. **Choose execution separately.** A handoff returns the approved identity. To prepare a run, select the provider and model with the orchestrator and follow [preview and import](planbundle.md). Preview does not create a run. Import requires confirmation of the displayed settings and revision; starting the run is separate. The planner's three-field receipt confirms content only. Import needs the orchestrator preview's four-field `approval` including `execution_sha256`; planning approval alone does not grant permission to import or start.

## Choosing a profile

| Project | First deliverable | What counts as evidence |
| --- | --- | --- |
| Software | A CLI counts two input lines and returns zero for empty input. | Confirm both outputs through the real CLI. The [two-stage example](../tests/fixtures/planbundle-v1.json) uses ordinary host review and can be previewed without a provider call. |
| Website | A visitor compares two plans on a phone and desktop and can reach the main action by keyboard. | Record the agreed viewport sizes, keyboard path, screenshot locations and who must approve the preview. Hosting is a separate choice. |
| Graphics | An icon has an editable source and a transparent 64×64 export. | Check dimensions, format and alpha separately from whether the user approves the design. Ask about reference-image rights before choosing assets. |
| Site using a graphic | Stage `art` produces `assets/mark.svg`; stage `page` depends on `art` and uses that asset in `index.html`. | Record the graphic's acceptance before the page uses it. Keep approval and artifact requirements visible across the handoff. |

The planning contract supports all three profiles, but the current executor does not enforce every acceptance type. For example, a site plan with required visual sign-off can be saved and approved; `bundle-preview` refuses to import it rather than silently dropping the check. Keep that requirement if it matters. Complete the gate manually outside the automated import, or explicitly revise the plan if the requirement itself changes.

## Local helper: a software pilot

Run the following from the target project's root after installing the skills. The helper needs Python 3.11+. On Unix use `python3` if needed. These steps do not need an API key.

```text
python -B .agents/skills/project-planner/scripts/planner.py new --id line-count --profile software --title "Count lines"
python -B .agents/skills/project-planner/scripts/planner.py list
python -B .agents/skills/project-planner/scripts/planner.py show --id line-count
```

For this pilot use a fresh temporary project and copy [the example bundle](../tests/fixtures/planbundle-v1.json) into it as `example.json`. In PowerShell, run the snippet below, replacing `N` with the generation returned by `show`. In daily use the skill performs these steps from the conversation. The private ledger below records why the sample uses standard input; the exported bundle contains only the shared decision.

```powershell
$planner = ".agents/skills/project-planner/scripts/planner.py"
python -c "import json; b=json.load(open('example.json', encoding='utf-8')); print(json.dumps({'bundle': b, 'decisions': [{'id':'stdin','text':'Read standard input.','reason':'Works with a shell pipeline.','status':'confirmed'}]}))" | python -B $planner save --id line-count --generation N
python -B $planner review --id line-count
```

Read the full review. **Only after explicit approval**, replace `N` and `DIGEST` below with the reviewed revision and digest. These are example placeholders, not authorizations.

```powershell
python -B $planner approve --id line-count --revision N --sha256 DIGEST
python -B $planner handoff --id line-count --revision N
```

If the plan changes, start a revision with `revise --id line-count --generation N` using the **current draft generation**, then save, review and approve again. A generation prevents concurrent draft overwrites; it is not a revision number or an approval. Keep the approved bundle separate from the orchestrator's generated run plan and never pass one as `plan=`.
