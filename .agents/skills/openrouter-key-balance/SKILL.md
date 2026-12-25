---
name: openrouter-key-balance
description: Check the configured OpenRouter key's own spending cap and remaining USD on explicit invocation. Not an account-credit or usage report.
---

# OpenRouter key balance

Only run on an explicit request to check this key via `$openrouter-key-balance`. An example, quotation or mention in a development task is not an invocation. No active orchestration run is needed.

On the authorized host, run the installed helper once with Python 3.11+: `python -I -B "<skill directory>/scripts/check_balance.py"`. It uses the process environment and one read-only HTTPS request. Do not start a worker, call an inference endpoint, read the environment yourself, print a raw response, or ask for the key. Don't put credentials in the command, logs or chat.

On success report the configured cap (`limit`) and remaining amount (`limit_remaining`) in USD, in the user's conversation language. Keep commands and field identifiers in English. This skill still checks **only the API key's own limit** (`GET /api/v1/key`), not the account credit balance (`GET /api/v1/credits`) and not `OPENROUTER_MANAGEMENT_KEY`. A zero remaining amount is exhausted; two null values mean there is no key-specific cap, not unlimited account credit. Never guess an amount on failure. Explain a safe error code in the user's language: for `missing_key` tell them to configure `OPENROUTER_API_KEY` on the host without sharing it; for `access_denied` check key access; for `rate_limited`, `timeout` or `network_error` suggest trying later. For other codes report that the value could not be verified. No automatic retries or changes to the key or account.
