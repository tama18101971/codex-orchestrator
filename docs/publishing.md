# Preparing a release

[Русская версия](ru/publishing.md)

Current version: `0.14.0`. Set `VERSION` (installers) and `SKILL_VERSION` in `.agents/skills/orchestrator/scripts/orchestrator.py` (run logs) to the same value. Update the version in both READMEs and both publishing guides, and add matching English and Russian changelog entries. Regenerate **both** standalone installation prompts with `python -B tests/build_install_prompt.py` after the final package edits. The tests require Python 3.11+ and PyYAML. The installers do not require Python.

## Local pre-release checks

On Windows with Windows PowerShell and PowerShell 7, run these from the repository root:

```powershell
python -B tests/test_runtime.py
python -B tests/test_openrouter_key_balance.py
python -B tests/test_budget_provider.py
python -B tests/test_budget_runs.py
python -B tests/test_planbundle.py
python -B tests/test_project_planner.py
python -B tests/test_installers.py --shell powershell.exe --other-shell pwsh
python -B tests/build_install_prompt.py --check
```

The runtime and skill tests use fixtures or local stubs, not paid providers. The installer tests use temporary projects; the prompt check compares both embedded packages with the current source without rewriting them. Check each exit code. The [CI workflow](../.github/workflows/test.yml) runs this suite on Windows, Linux and macOS. Before tagging a release, verify CI for the exact revision to be tagged and report native Codex pilot results separately. A green matrix does not confirm access to a model.

## Documentation checklist

Apply the same language policy to every present and future project skill. Keep executable skill instructions, command names, flags, and built-in script messages in English. In conversation, give guidance and explain errors in the user's language without translating commands, field names, or error codes.

For every public documentation change, update the canonical English page and its complete Russian counterpart in `docs/ru/` together. Put a relative “Русская версия” link near the top of the English page and an “English version” link back on the translation. Verify both links, section anchors, and examples before release.

**GitHub description**

> Universal multi-agent orchestrator skill for OpenAI Codex with dynamic model selection, configurable reasoning, independent code review and controlled Git workflow.

**Topics**

`codex`, `openai`, `ai-agents`, `multi-agent`, `agent-skills`, `subagents`, `orchestrator`, `coding-agents`, `developer-tools`.

**License**

Released under the MIT license. Copyright holder: Dmitriy Gorin. [LICENSE](../LICENSE)

Before publishing for the first time, review the commit contents, run CI, and obtain approval to create the remote repository and publish.
