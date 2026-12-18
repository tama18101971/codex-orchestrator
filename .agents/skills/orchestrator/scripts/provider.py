"""Isolated Codex exec transport for OpenRouter. No SDK or shared Codex session."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

API = "https://openrouter.ai/api/v1"
KEY = "OPENROUTER_API_KEY"
LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
RETRY = {"network", "rate_limit", "overloaded"}


class Failure(Exception):
    def __init__(self, code, detail="", delay=None):
        self.code, self.detail, self.delay = code, detail, delay
        super().__init__(code, detail)


def classify(message):
    for pattern, code in [
        (r"\b401\b|invalid.api.key|unauthorized", "invalid_key"),
        (r"\b402\b|insufficient.credit|quota.exceeded|credit.limit", "quota"),
        (r"\b403\b", "forbidden"),
        (r"\b404\b|model.not.found|no endpoints", "model_unavailable"),
        (r"\b429\b|rate.limit", "rate_limit"),
        (r"\b50[0234]\b", "overloaded"),
        (r"sandbox|package identity", "sandbox"),
        (r"\b(400|422)\b|unsupported|unknown field|unknown configuration", "incompatible"),
        (r"connection refused|dns|failed to connect|error sending request", "network"),
    ]:
        if re.search(pattern, message, re.I):
            return code
    return "cli_error"


def check_model(entry, effort):
    params = entry.get("supported_parameters") or []
    if "tools" not in params:
        raise Failure("tools_unavailable")
    if entry["id"].endswith(":free"):
        prices = entry.get("pricing", {})
        if any(float(prices.get(k, -1)) != 0 for k in ("prompt", "completion")):
            raise Failure("free_unconfirmed")
    reasoning = entry.get("reasoning") or {}
    advertised = reasoning.get("supported_efforts", [])
    levels = [v for v in LEVELS if (advertised is None or v in advertised)
              and not (v == "none" and reasoning.get("mandatory"))]
    if effort is not None and effort not in levels:
        raise Failure("unsupported_effort", levels)
    top = entry.get("top_provider") or {}
    return dict(model=entry["id"], efforts=levels, context=entry.get("context_length"),
                max_output=top.get("max_completion_tokens"),
                structured="structured_outputs" in params)


def catalog(model, effort, timeout=15):
    try:
        with urlopen(API + "/models", timeout=timeout) as response:
            entries = json.load(response)["data"]
    except HTTPError as exc:
        raise Failure(classify(str(exc.code)), delay=exc.headers.get("Retry-After")) from None
    except (TimeoutError, URLError, OSError):
        raise Failure("network") from None
    for entry in entries:
        if entry["id"] == model:
            return check_model(entry, effort)
    raise Failure("model_unavailable")


def isolated_env(directory):
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
            "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
            "LANG", "LC_ALL", "TERM"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(CODEX_HOME=str(directory), USERPROFILE=str(directory), HOME=str(directory),
               TMP=str(directory), TEMP=str(directory), TMPDIR=str(directory),
               OPENROUTER_API_KEY=os.environ[KEY])
    return env


def arguments(work, info, effort, readonly=False, tools=()):
    binary = shutil.which("codex")
    if not binary or Path(binary).suffix.lower() in (".cmd", ".bat"):
        raise Failure("codex_binary_required")
    args = [binary, "--no-daemon", "-a", "never", "exec", "--strict-config",
            "--ignore-user-config", "--no-subagents", "--ephemeral", "--skip-git-repo-check",
            "--json", "-m", info["model"], "-C", str(work)]
    for feature in ("multi_agent_v2", "plugins", "hooks", "view_image", "goals",
                    "image_generation", "defer_async_user_messaging", "send_message_to_user_async"):
        args.extend(["--disable", feature])
    settings = {
        "approval_policy": "never", "web_search": "disabled", "skills.bundled.enabled": False,
        "default_permissions": "worker", "permissions.worker.network.enabled": False,
        "shell_environment_policy.inherit": "core",
        "shell_environment_policy.filters.OPENROUTER_API_KEY": "exclude",
        "model_provider": "openrouter", "model_providers.openrouter.name": "OpenRouter",
        "model_providers.openrouter.base_url": API, "model_providers.openrouter.env_key": KEY,
        "model_providers.openrouter.wire_api": "responses",
        "model_providers.openrouter.supports_websockets": False,
        "model_providers.openrouter.request_max_retries": 0,
        "model_providers.openrouter.stream_max_retries": 0,
    }
    if os.name == "nt":
        settings["windows.sandbox"] = "mxc"
    if effort is not None:
        settings["model_reasoning_effort"] = effort
    if info.get("context"):
        settings["model_context_window"] = int(info["context"])
    for key, value in settings.items():
        args.extend(["-c", key + "=" + json.dumps(value, ensure_ascii=False)])
    fs = {":minimal": "read", ":workspace_roots": "read" if readonly else "write"}
    for path in tools:
        fs[str(path)] = "read"
    table = ",".join(json.dumps(k, ensure_ascii=False) + "=" + json.dumps(v) for k, v in fs.items())
    args.extend(["-c", "permissions.worker.filesystem={" + table + "}", "-"])
    return args


def process(args, prompt, work, env, timeout):
    with subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=os.name != "nt") as child:
        try:
            stdout, stderr = child.communicate(prompt.encode(), timeout=timeout)
        except (KeyboardInterrupt, subprocess.TimeoutExpired) as exc:
            if os.name == "nt":
                try:
                    subprocess.run([os.path.join(os.environ["SYSTEMROOT"], "System32", "taskkill.exe"),
                                    "/F", "/T", "/PID", str(child.pid)], capture_output=True, timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            else:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child.kill()
            child.wait()
            raise Failure("timeout" if isinstance(exc, subprocess.TimeoutExpired) else "cancelled") from None
        return child.returncode, stdout, stderr


def interpret(code, stdout, stderr, stats):
    # Raw output may contain source, command output and credentials. Never forward diagnostics.
    stats["exit_code"] = code
    messages = [stderr.decode("utf-8", "replace")]
    last = completed = None
    failed = ran_tools = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            raise Failure("invalid_events") from None
        kind = event.get("type")
        if kind in ("error", "turn.failed"):
            messages.append(str(event))
            failed = True
        if kind in ("item.started", "item.completed"):
            item = event["item"]
            if item["type"] in ("command_execution", "file_change", "mcp_tool_call"):
                ran_tools = True
            if item["type"] == "agent_message" and kind == "item.completed":
                last = item["text"]
        if kind == "turn.completed":
            completed = event.get("usage") or {}
    if completed is not None:
        for key in ("input_tokens", "output_tokens", "cached_input_tokens",
                    "reasoning_output_tokens", "cost"):
            value = completed.get(key)
            # Codex synthesizes zeros for missing optional breakdowns.
            if key in ("cached_input_tokens", "reasoning_output_tokens") and value == 0:
                value = None
            if isinstance(value, (int, float)):
                stats[key] = value
    if failed or code:
        message = "\n".join(messages)
        match = re.search(r"retry-after[:= ]+(\d+)", message, re.I)
        error = Failure(classify(message), delay=match.group(1) if match else None)
        error.partial = ran_tools or last is not None
        raise error
    if not last or completed is None:
        raise Failure("missing_result")
    if os.environ[KEY] in last:
        raise Failure("secret_in_result")
    try:
        report = json.loads(last)
        if not isinstance(report, dict) or report["status"] not in ("done", "blocked"):
            raise ValueError
        if not isinstance(report["summary"], str) or not isinstance(report["done"], list):
            raise ValueError
        for key in ("build", "tests"):
            if report[key] not in ("passed", "failed", "skipped"):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Failure("invalid_report") from None
    return {k: report[k] for k in ("status", "done", "summary", "build", "tests")}


def run(work, prompt, model, effort, stats, unchanged, timeout=1800, readonly=False, tools=()):
    if not os.environ.get(KEY, "").strip():
        raise Failure("missing_key")
    if os.environ[KEY] in prompt:
        raise Failure("secret_in_prompt")
    end = time.monotonic() + timeout
    info = None
    for attempt in range(3):
        try:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise Failure("timeout")
            if info is None:
                info = catalog(model, effort, min(15, remaining))
            if len(prompt.encode()) > min(65536, info.get("context") or 65536):
                raise Failure("prompt_too_large")
            with tempfile.TemporaryDirectory(prefix="worker-config-") as directory:
                args = arguments(work, info, effort, readonly, tools)
                stats["launches"] += 1
                result = process(args, prompt, work, isolated_env(directory),
                                 max(0, end - time.monotonic()))
            return interpret(*result, stats)
        except Failure as exc:
            if (exc.code not in RETRY or attempt == 2 or getattr(exc, "partial", False)
                    or not unchanged()):
                raise
            delay = 2 ** (attempt + 1)
            if exc.delay:
                if not str(exc.delay).isdigit():
                    raise
                delay = max(delay, int(exc.delay))
            if time.monotonic() + delay >= end:
                raise
            stats["retries"] += 1
            time.sleep(delay)
