# Troubleshooting

[Русская версия](ru/troubleshooting.md)

| Symptom | What to do |
| --- | --- |
| Calling the skill by name does not work | Start a new session at the target project root. Confirm that `.agents/skills/orchestrator/SKILL.md` exists and that the active instructions contain the fallback rule. `AGENTS.override.md` takes precedence. |
| The skill is missing from the initial list | Try the text invocation via `AGENTS.md` or the explicit skills selector. The client may hide skills for which implicit invocation is disabled. |
| The client rejects the model or reasoning level | Check which models and efforts the current environment makes available. Specify another available ID and effort explicitly. Obsolete aliases are not automatically remapped. |
| Dynamic spawning is unavailable | Check that your client supports built-in subagents. If a local role is already configured for the requested model and effort, give the orchestrator its name. |
| The installer finds an unmanaged skill or damaged markers | Back up the conflicting files and compare them with the distribution. Migrate manually or restore the managed block from a prior backup. |
| An installed file has been edited | Save your version separately. To update or uninstall automatically, first restore the previous bytes matching the manifest hash. If you cannot, remove only the files and section you have positively identified, by hand. |
| `snapshot_io` on Windows with `operation=promote_base` and `winerror=5` | Windows denied renaming the initial snapshot to `base`. The stage stopped before the executor started; no model request was sent for this attempt. Use `$orchestrator status` in the same repository and check which process holds the snapshot directory open. Keep isolation enabled and do not delete the run. Once the directory is no longer locked, explicitly retry the interrupted stage. |
| `project_busy` after a controller stopped | In the same repository, run `$orchestrator status` and check the OS process list for controllers, installers, and uninstallers using that repository. Do not remove a live lock or infer abandonment from its age. If ownership is uncertain, leave it alone. Only after confirming that none of them is active may you manually remove the **empty** `.codex-orchestrator.lock` directory (never `.codex-orchestrator/`). Check status again, then explicitly resume the paused run. |
| The lock directory was left behind | First confirm that no installer, uninstaller, or orchestrator control process is running in this project. For a known run, check `status ID` and the OS process list; `status` does not release the lock. Never remove a running process's lock. Compare the files and manifest with the latest backup. Only then remove the empty lock directory and repeat the dry run. |

On Windows, follow the applicable PowerShell execution policy. If your organization's policy prevents running local scripts, use [manual installation](installation.md).
