## Project-local Codex skills

If the current task starts with the separate command `$orchestrator`, including in a new session, read `.agents/skills/orchestrator/SKILL.md` relative to the project root and follow its instructions. Quotations, examples, and requests to modify the skill itself do not activate the workflow. Without an explicit command, work normally. If the skill file is unavailable, report this and stop before launching an executor.

Only when explicitly asked to use `$openrouter-key-balance`, follow `.agents/skills/openrouter-key-balance/SKILL.md` from the project root. This is a separate, read-only host operation; it does not start the orchestrator or a model.

Only when the current request starts with the separate command `$project-planner`, follow `.agents/skills/project-planner/SKILL.md` from the project root. A quotation, example, or request to edit this skill does not activate it. Plan in the user's language. Only explicit approval of the reviewed revision freezes it; approval never imports a plan, starts work, or authorizes spending. Handoff requires a separate user choice.
