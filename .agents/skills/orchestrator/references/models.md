# Built-in Codex subagent models

Snapshot from **2026-12-19** using `functions.list_agent_models` in the current client. The launch parameters listed below were verified at that time. The distribution documentation separately describes historical trials with eight models.

| Short alias | Generation alias | Exact ID | Supported `effort` values |
| --- | --- | --- | --- |
| `luna` | `luna-6` | `gpt-6-luna` | `low`, `medium`, `high`, `xhigh`, `max` |
| | `luna-5.6` | `gpt-5.6-luna` | `low`, `medium`, `high`, `xhigh`, `max` |
| `sol` | `sol-6.2` | `gpt-6.2-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `sol-6.1` | `gpt-6.1-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `sol-6` | `gpt-6-sol` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| `terra` | `terra-6.1` | `gpt-6.1-terra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| `astra` | `astra-6.2` | `gpt-6.2-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |
| | `astra-6.3` | `gpt-6.3-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent` |
| | `astra-6` | `gpt-6-astra` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra` |

Short aliases stay bound to the IDs shown. Add new generations as separate rows with unambiguous generation aliases. Reassign a short alias only by explicit decision. Accept a full ID from the live catalog even without a row here. If the catalog tool is unavailable, this table is a provisional snapshot.
