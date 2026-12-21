# Preparing a release

[Русская версия](ru/publishing.md)

The current version is `0.11.1`. When releasing, update `VERSION` for the installers and `SKILL_VERSION` in `orchestrator.py` for the log. After changing the package, rebuild `INSTALL_PROMPT.md` with `python tests/build_install_prompt.py` and run the checks. GitHub Actions checks formats, verifies that the prompt matches the distribution, and runs installer lifecycle and runtime tests without network calls. Tests require Python 3.11+ and PyYAML. The installers do not require Python.

## Local pre-release checks

On Windows with Windows PowerShell and PowerShell 7, run these from the repository root:

```powershell
python tests/test_runtime.py
python tests/test_installers.py --shell powershell.exe --other-shell pwsh
python tests/build_install_prompt.py --check
```

The first command tests the protocol and state transitions without a real provider; the second installs and removes the skill in temporary projects; the third compares the embedded package against current source files without regenerating it. Check each command's exit code. The [CI workflow](../.github/workflows/test.yml) lists the platform matrix, including the Unix installers. Passing local checks does not confirm access to a particular model or create a release.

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
