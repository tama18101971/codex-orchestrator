"""Isolated Codex exec transport for OpenRouter. No SDK or shared Codex session."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import http.client
import importlib.util
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shlex
import shutil
import signal
import socket
from socketserver import TCPServer
import ssl
import sys
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

API = "https://openrouter.ai/api/v1"
KEY = "OPENROUTER_API_KEY"
MANAGEMENT_KEY = "OPENROUTER_MANAGEMENT_KEY"
SECRET_KEYS = (KEY, MANAGEMENT_KEY)
MAX_ERROR_BYTES = 64 * 1024
MAX_IN_FLIGHT_RETRIES = 3
MAX_IN_FLIGHT_WAIT_S = 60.0
DEFAULT_IN_FLIGHT_WAIT_S = 5.0
TRANSIENT_BALANCE_ERRORS = {"rate_limited", "network_error", "provider_unavailable", "timeout"}
PAUSE_LIMIT_SOURCES = {
    "openrouter_credits": ("account_balance", "Account credits exhausted"),
    "openrouter_key_limit": ("key_limit", "API key credit limit exhausted"),
    "openrouter_guardrail_budget": ("effective_budget", "Guardrail budget limit exceeded"),
    "openrouter_workspace_budget": ("effective_budget", "Workspace budget limit exceeded"),
}
_BUDGET_SESSION = threading.local()


def secret_values(environ=None):
    source = os.environ if environ is None else environ
    return tuple(value for name in SECRET_KEYS if (value := source.get(name, "")))


def contains_secret(value, environ=None):
    if isinstance(value, (bytes, bytearray)):
        return any(secret.encode("utf-8") in value for secret in secret_values(environ))
    return any(secret in value for secret in secret_values(environ))


def redact_secrets(text, environ=None):
    for secret in secret_values(environ):
        text = text.replace(secret, "[redacted]")
    return text


def stripped_env(environ=None):
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if k.upper() not in SECRET_KEYS}


@contextmanager
def budget_session(state):
    previous = getattr(_BUDGET_SESSION, "state", None)
    _BUDGET_SESSION.state = state
    try:
        yield state
    finally:
        _BUDGET_SESSION.state = previous
DEFAULT_TIMEOUT = 3600
PROBE_TIMEOUT = 20
LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
RETRY = {"network", "rate_limit", "overloaded"}
NETWORK_ERRORS = {
    "dns": r"\bdns\b|failed to lookup address|name or service not known|getaddrinfo",
    "timeout": r"\b(?:timed? out|timeout)\b",
    "refused": r"connection refused",
    "disconnected": r"connection (?:reset|closed|aborted)|stream disconnected|broken pipe",
    "tls": r"\btls\b|\bssl\b|certificate verify failed",
    "request_failed": r"failed to connect|error sending request|network is unreachable",
}


class Failure(Exception):
    def __init__(self, code, detail="", delay=None):
        self.code, self.detail, self.delay = code, detail, delay
        super().__init__(code, detail)


def network_reason(message):
    # Return only fixed labels, never an exception, URL, event or CLI output.
    return next((reason for reason, pattern in NETWORK_ERRORS.items() if re.search(pattern, message, re.I)), None)


def mxc_reason(message):
    if re.search(r"app runtime provisioning service is unavailable", message, re.I):
        return "mxc_provisioning_unavailable"
    if re.search(r"\b0x800706d9\b", message, re.I):
        return "mxc_0x800706d9"
    if re.search(r"open sandbox provisioning service|CodexSandboxService", message, re.I):
        return "mxc_service_unavailable"
    if re.search(r"CreateProcessSecurityEnvironment|MXC launcher", message, re.I):
        return "mxc_environment_failed"
    return None


def classify(message):
    if mxc_reason(message):
        return "sandbox"
    for pattern, code in [
        (r"\b401\b|invalid.api.key|unauthorized", "invalid_key"),
        (r"\b402\b|insufficient.credit|quota.exceeded|credit.limit", "quota"),
        (r"\b403\b", "forbidden"),
        (r"\b404\b|model.not.found|no endpoints", "model_unavailable"),
        (r"\b429\b|rate.limit", "rate_limit"),
        (r"\b50[0234]\b", "overloaded"),
        (r"sandbox|package identity", "sandbox"),
        (r"\b(400|422)\b|unsupported|unknown field|unknown configuration", "incompatible"),
    ]:
        if re.search(pattern, message, re.I):
            return code
    return "network" if network_reason(message) else "cli_error"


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


def validate_endpoint(endpoint):
    if not isinstance(endpoint, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*", endpoint):
        raise Failure("bad_endpoint")


def catalog_data(path, timeout):
    try:
        with urlopen(API + path, timeout=timeout) as response:
            return json.load(response)["data"]
    except HTTPError as exc:
        raise Failure(classify(str(exc.code)), delay=exc.headers.get("Retry-After")) from None
    except OSError as exc:
        cause = exc.reason if isinstance(exc, URLError) else exc
        for kind, reason in ((socket.gaierror, "dns"), (TimeoutError, "timeout"),
                             (ConnectionRefusedError, "refused"), (ssl.SSLError, "tls"),
                             (ConnectionError, "disconnected")):
            if isinstance(cause, kind):
                break
        else:
            reason = network_reason(str(cause)) or "request_failed"
        raise Failure("network", dict(source="catalog", reason=reason)) from None


def catalog(model, effort, timeout=15, endpoint=None):
    if endpoint is not None:
        validate_endpoint(endpoint)
    deadline = time.monotonic() + timeout
    entries = catalog_data("/models", timeout)
    entry = next((e for e in entries if e["id"] == model), None)
    if entry is None:
        raise Failure("model_unavailable")
    info = check_model(entry, effort)
    if endpoint is None:
        return info
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Failure("timeout")
    data = catalog_data("/models/" + quote(model, safe="/:") + "/endpoints", remaining)
    if data.get("id") != model:
        raise Failure("model_unavailable")
    available = {e["tag"]: e for e in data["endpoints"] if e.get("tag") and e.get("status") == 0}
    if endpoint not in available:
        raise Failure("endpoint_unavailable", sorted(available))
    selected = available[endpoint]
    params = selected.get("supported_parameters") or []
    if "tools" not in params:
        raise Failure("tools_unavailable", endpoint)
    if not {"reasoning", "reasoning_effort"}.intersection(params):
        info["efforts"] = []
        if effort is not None:
            raise Failure("unsupported_effort", [])
    if model.endswith(":free"):
        check_model(dict(entry, pricing=selected.get("pricing") or {}), None)
    info.update(endpoint=endpoint, provider_name=selected.get("provider_name"),
                quantization=selected.get("quantization"), structured="structured_outputs" in params)
    for key, field in (("context", "context_length"), ("max_output", "max_completion_tokens")):
        if limit := selected.get(field):
            info[key] = min(info[key] or limit, limit)
    return info


def isolated_env(directory, *, with_key=True):
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
            "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
            "LANG", "LC_ALL", "TERM"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(CODEX_HOME=str(directory), USERPROFILE=str(directory), HOME=str(directory),
               TMP=str(directory), TEMP=str(directory), TMPDIR=str(directory))
    if with_key:
        env[KEY] = os.environ[KEY]
    return env


def _is_cargo_home(path):
    if path.name.lower() == ".cargo":
        return True
    env_cargo = os.environ.get("CARGO_HOME", "").strip()
    if env_cargo:
        try:
            if Path(env_cargo).resolve(strict=False) == path.resolve(strict=False):
                return True
        except (OSError, ValueError, RuntimeError):
            pass
    if any((path / name).exists() for name in ("credentials", "credentials.toml", ".package-cache", ".global-cache")):
        return True
    if (path / "registry").is_dir() or (path / "git").is_dir():
        return True
    cargo_bin = path / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")
    return cargo_bin.is_file()


def tool_settings(work, tools, fs, readonly, *, env_paths=()):
    """Expose the current Python and explicitly selected SDKs to command tools."""
    paths = []
    variables = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider"}
    for path in tools:
        if (path / "penv").is_dir() and (path / "platforms").is_dir():
            for sub in ("penv", "python3", "packages", "platforms"):
                if (path / sub).is_dir():
                    fs[str(path / sub)] = "read"
            for name in ("packages", "platforms"):
                if not readonly:
                    fs[str(path / (name + ".lock"))] = "write"
                variables["PLATFORMIO_" + name.upper() + "_DIR"] = str(path / name)
            variables.update(PLATFORMIO_CORE_DIR=str(work / ".pio" / "core"),
                             PLATFORMIO_SETTING_ENABLE_TELEMETRY="false",
                             PLATFORMIO_SETTING_CHECK_PLATFORMIO_INTERVAL="0")
            paths.append(path / "penv" / ("Scripts" if os.name == "nt" else "bin"))
        elif _is_cargo_home(path):
            # Never expose Cargo root, credentials, or config files: mount only bin, registry, and git read-only.
            for sub in ("bin", "registry", "git"):
                if (path / sub).is_dir():
                    fs[str(path / sub)] = "read"
            variables["CARGO_HOME"] = str(path)
            variables["CARGO_TARGET_DIR"] = str(work / "target")
            if (path / "bin").is_dir():
                paths.append(path / "bin")
        elif (path / "toolchains").is_dir() and (path / "settings.toml").is_file():
            fs[str(path)] = "read"
            variables["RUSTUP_HOME"] = str(path)
        else:
            fs[str(path)] = "read"
            paths.append(path)
    for raw in env_paths:
        exe = Path(raw)
        try:
            if not exe.is_absolute():
                continue
            resolved = exe.resolve(strict=False)
            parent = resolved.parent
            if not parent.is_dir() or parent == Path.home() or parent == Path(parent.anchor):
                continue
            root_dir = parent.parent if (parent.parent / "pyvenv.cfg").is_file() else parent
            if root_dir == Path.home() or root_dir == Path(root_dir.anchor):
                root_dir = parent
            fs[str(root_dir)] = "read"
            paths.append(parent)
            if (parent.parent / "pyvenv.cfg").is_file():
                try:
                    for line in (parent.parent / "pyvenv.cfg").read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.lower().startswith("home") and "=" in line:
                            base_home = Path(line.split("=", 1)[1].strip())
                            if base_home.is_dir() and base_home != Path.home() and base_home != Path(base_home.anchor):
                                fs[str(base_home)] = "read"
                except OSError:
                    pass
        except (OSError, ValueError, RuntimeError):
            continue
    if os.name == "nt":
        for path in {Path(sys.base_prefix), Path(sys.executable).parent}:
            if (path / "python.exe").is_file() and (path / "Lib").is_dir() and path != Path.home():
                fs[str(path)] = "read"
                paths.append(path)
    variables["PATH"] = os.pathsep.join([*map(str, paths), os.environ.get("PATH", "")])
    return {"shell_environment_policy.set." + k: v for k, v in variables.items()}


MAX_OUTPUT_TAIL_BYTES = 16384


def copy_node_modules_safe(source, dest):
    """Copy an explicitly specified node_modules directory without escaping links or cycles."""
    import stat
    src_root = Path(source).resolve(strict=True)
    if not src_root.is_dir():
        raise Failure("invalid_tool_dir", str(source))
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise Failure("unsafe_snapshot", "node_modules")
    dest.mkdir(parents=True, exist_ok=True)

    def _is_reparse(meta):
        return stat.S_ISLNK(meta.st_mode) or bool(getattr(meta, "st_file_attributes", 0) & 1024)

    def _walk_copy(current_src, current_dst, rel_prefix, active_dirs):
        current_dst.mkdir(parents=True, exist_ok=True)
        with os.scandir(current_src) as entries:
            items = list(entries)
        for entry in items:
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            src_path = Path(entry.path)
            dst_path = current_dst / name
            meta = src_path.lstat()
            if _is_reparse(meta):
                try:
                    resolved = src_path.resolve(strict=True)
                except (OSError, RuntimeError):
                    raise Failure("unsafe_node_modules_link", rel) from None
                if not resolved.is_relative_to(src_root):
                    raise Failure("unsafe_node_modules_link", rel)
                if resolved.is_dir():
                    if resolved in active_dirs:
                        raise Failure("node_modules_link_cycle", rel)
                    active_dirs.add(resolved)
                    try:
                        _walk_copy(resolved, dst_path, rel, active_dirs)
                    finally:
                        active_dirs.discard(resolved)
                elif resolved.is_file():
                    shutil.copy2(resolved, dst_path)
                continue
            if stat.S_ISDIR(meta.st_mode):
                resolved = src_path.resolve(strict=True)
                if resolved in active_dirs:
                    raise Failure("node_modules_link_cycle", rel)
                active_dirs.add(resolved)
                try:
                    _walk_copy(src_path, dst_path, rel, active_dirs)
                finally:
                    active_dirs.discard(resolved)
            elif stat.S_ISREG(meta.st_mode):
                shutil.copy2(src_path, dst_path)

    _walk_copy(src_root, dest, "", {src_root})


def patch_tool(directory, binary):
    # Pass a single Unicode argument directly, bypassing cmd.exe quoting and MSYS.
    (directory / "apply_patch.cmd").write_bytes(
        b'@echo off\r\npython.exe -I -B "%~dp0patch.py"\r\n')
    (directory / "patch.py").write_text(
        "import subprocess, sys\n"
        "patch = sys.stdin.buffer.read().decode('utf-8-sig').strip().replace('\\r\\n', '\\n')\n"
        f"sys.exit(subprocess.call([{binary!r}, '--codex-run-as-apply-patch', patch]))\n",
        encoding="utf-8")


def codex_binary():
    hint = "Install Codex CLI and ensure the codex executable is on PATH."
    binary = shutil.which("codex")
    if not binary or Path(binary).suffix.lower() in (".cmd", ".bat"):
        raise Failure("codex_binary_required", hint)
    # Windows executable search may include the current project before PATH.
    if os.name == "nt" and (Path(binary).suffix.lower() != ".exe" or not Path(binary).is_absolute()
                            or Path(binary).resolve().is_relative_to(Path.cwd().resolve())):
        raise Failure("codex_binary_required", hint)
    return binary


def worker_config(work, readonly, tools, helper, binary, *, env_paths=()):
    fs = {":minimal": "read", ":workspace_roots": "read" if readonly else "write"}
    if helper is not None:
        patch_tool(helper, binary)
        tools = (helper, *tools)
    settings = {
        "default_permissions": "worker", "permissions.worker.network.enabled": False,
        "shell_environment_policy.inherit": "core",
        "shell_environment_policy.filters.OPENROUTER_API_KEY": "exclude",
        "shell_environment_policy.filters.OPENROUTER_MANAGEMENT_KEY": "exclude",
    }
    if os.name == "nt":
        settings["windows.sandbox"] = "mxc"
    settings.update(tool_settings(work, tools, fs, readonly, env_paths=env_paths))
    args = []
    for key, value in settings.items():
        args.extend(["-c", key + "=" + json.dumps(value, ensure_ascii=False)])
    table = ",".join(json.dumps(k, ensure_ascii=False) + "=" + json.dumps(v) for k, v in fs.items())
    return args + ["-c", "permissions.worker.filesystem={" + table + "}"]


def _kill_process_tree(child):
    if os.name == "nt":
        try:
            subprocess.run([os.path.join(os.environ["SYSTEMROOT"], "System32", "taskkill.exe"),
                            "/F", "/T", "/PID", str(child.pid)], env=stripped_env(),
                           capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.kill()


def _oem_encoding():
    if os.name == "nt":
        try:
            import ctypes
            cp = ctypes.windll.kernel32.GetOEMCP()
            if cp:
                return f"cp{cp}"
        except (OSError, AttributeError):
            pass
        return "cp866"
    return "utf-8"


def _decode_line(raw_line, oem=None):
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError:
        fallback = oem or (_oem_encoding() if os.name == "nt" else None)
        if fallback and fallback.lower() != "utf-8":
            try:
                return raw_line.decode(fallback, errors="replace")
            except LookupError:
                pass
        return raw_line.decode("utf-8", errors="replace")


def _decode_output_bytes(raw_bytes, oem=None):
    normalized = raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\x00", b"")
    encoding = oem or _oem_encoding()
    return "\n".join(_decode_line(line, encoding) for line in normalized.split(b"\n"))


class _CounterScanner:
    """Stateful line-by-line parser for unittest, pytest, cargo test, and node --test summaries."""
    def __init__(self):
        self.unittest_total = None
        self.counts = {}

    def feed(self, text):
        stripped = text.strip()
        # Check cargo test before pytest because cargo lines also contain 'in Xs' and 'N passed'.
        if m := re.search(
                r"test result: (?:ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored;", stripped):
            self.counts.update(passed=int(m.group(1)), failed=int(m.group(2)), skipped=int(m.group(3)))
        elif re.search(r"\bin\s+\d+(?:\.\d+)?s\b", stripped) and re.search(
                r"\b\d+\s+(?:passed|failed|errors?|skipped|deselected|warnings?)\b", stripped):
            for field, pattern in (
                ("passed", r"(\d+)\s+passed\b"),
                ("failed", r"(\d+)\s+failed\b"),
                ("errors", r"(\d+)\s+errors?\b"),
                ("skipped", r"(\d+)\s+skipped\b"),
                ("deselected", r"(\d+)\s+deselected\b"),
                ("warnings", r"(\d+)\s+warnings?\b"),
            ):
                if m := re.search(pattern, stripped):
                    self.counts[field] = int(m.group(1))
        elif m := re.fullmatch(r"Ran\s+(\d+)\s+tests?\s+in\s+[\d.]+s", stripped):
            self.unittest_total = int(m.group(1))
        elif self.unittest_total is not None:
            if stripped == "OK" or stripped.startswith("OK ("):
                skip = int(ms.group(1)) if (ms := re.search(r"skipped=(\d+)", stripped)) else 0
                self.counts.update(passed=max(0, self.unittest_total - skip), failed=0, errors=0, skipped=skip)
                self.unittest_total = None
            elif stripped.startswith("FAILED ("):
                fail = int(mf.group(1)) if (mf := re.search(r"failures=(\d+)", stripped)) else 0
                err = int(me.group(1)) if (me := re.search(r"errors=(\d+)", stripped)) else 0
                skip = int(ms.group(1)) if (ms := re.search(r"skipped=(\d+)", stripped)) else 0
                self.counts.update(passed=max(0, self.unittest_total - fail - err - skip),
                                   failed=fail, errors=err, skipped=skip)
                self.unittest_total = None
        elif m := re.search(r"(?:^|\s)pass\s+(\d+)$", stripped):
            if "ℹ" in text or stripped.startswith("pass "):
                self.counts["passed"] = int(m.group(1))
        elif m := re.search(r"(?:^|\s)fail\s+(\d+)$", stripped):
            if "ℹ" in text or stripped.startswith("fail "):
                self.counts["failed"] = int(m.group(1))
        elif m := re.search(r"(?:^|\s)skipped\s+(\d+)$", stripped):
            if "ℹ" in text or stripped.startswith("skipped "):
                self.counts["skipped"] = int(m.group(1))


def _parse_test_counters(lines):
    """Extract only reliably matched test/warning counters from output lines."""
    scanner = _CounterScanner()
    for line in lines:
        scanner.feed(line)
    return dict(scanner.counts)


class _BoundedTail:
    """Thread-safe bounded byte tail buffer with stateful line counter scanning."""
    def __init__(self, limit=MAX_OUTPUT_TAIL_BYTES, oem=None):
        self.limit = limit
        self.oem = oem or _oem_encoding()
        self.buf = bytearray()
        self.truncated = False
        self.lock = threading.Lock()
        self.line_buf = bytearray()
        self.scanner = _CounterScanner()

    def _scan_line(self, raw_line):
        self.scanner.feed(_decode_line(raw_line, self.oem))

    def feed(self, chunk):
        if not chunk:
            return
        with self.lock:
            self.buf.extend(chunk)
            if len(self.buf) > self.limit:
                self.truncated = True
                del self.buf[:-self.limit]
            self.line_buf.extend(chunk)
            while (pos := self.line_buf.find(b"\n")) >= 0:
                line = bytes(self.line_buf[:pos])
                del self.line_buf[:pos + 1]
                self._scan_line(line)
            if len(self.line_buf) > 4096:
                del self.line_buf[:-4096]

    def finalize(self):
        with self.lock:
            if self.line_buf:
                self._scan_line(bytes(self.line_buf))
                self.line_buf.clear()
            return bytes(self.buf), self.truncated, dict(self.scanner.counts)


_PS_VALIDATOR = (
    "$__src = $env:ORCHESTRATOR_CHECK_CMD\n"
    "$__tok = $null; $__err = $null\n"
    "$__ast = [System.Management.Automation.Language.Parser]::ParseInput($__src, [ref]$__tok, [ref]$__err)\n"
    "if ($__err.Count -gt 0) { [Console]::Error.WriteLine($__err[0].Message); exit 2 }\n"
    "if ($__ast.ParamBlock -or $__ast.BeginBlock -or $__ast.ProcessBlock -or $__ast.DynamicParamBlock) { exit 2 }\n"
    "$__stmts = @($__ast.EndBlock.Statements)\n"
    "if ($__stmts.Count -eq 0) { exit 2 }\n"
    "for ($__i = 0; $__i -lt ($__stmts.Count - 1); $__i++) {\n"
    "  if ($__stmts[$__i] -isnot [System.Management.Automation.Language.AssignmentStatementAst]) { exit 2 }\n"
    "}\n"
    "if ($__stmts[-1] -isnot [System.Management.Automation.Language.PipelineAst]) { exit 2 }\n"
    "$__bad = $__ast.FindAll({\n"
    "  param($n)\n"
    "  ($n -is [System.Management.Automation.Language.IfStatementAst]) -or\n"
    "  ($n -is [System.Management.Automation.Language.LoopStatementAst]) -or\n"
    "  ($n -is [System.Management.Automation.Language.TryStatementAst]) -or\n"
    "  ($n -is [System.Management.Automation.Language.SwitchStatementAst]) -or\n"
    "  ($n -is [System.Management.Automation.Language.FunctionDefinitionAst]) -or\n"
    "  ($n -is [System.Management.Automation.Language.TrapStatementAst]) -or\n"
    "  (($n -ne $__ast.EndBlock) -and ($n -is [System.Management.Automation.Language.StatementBlockAst]) -and ($n.Statements.Count -gt 1)) -or\n"
    "  (($n -ne $__ast) -and ($n -is [System.Management.Automation.Language.ScriptBlockAst]) -and ($n.ParamBlock -or $n.BeginBlock -or $n.ProcessBlock -or ($n.EndBlock -and $n.EndBlock.Statements.Count -gt 1)))\n"
    "}, $true)\n"
    "if ($__bad.Count -gt 0) { exit 2 }\n"
    "exit 0"
)

_PS_BOOTSTRAP = (
    "$ErrorActionPreference = 'Continue'\n"
    "$global:LASTEXITCODE = $null\n"
    "$__src = $env:ORCHESTRATOR_CHECK_CMD\n"
    "Remove-Item Env:ORCHESTRATOR_CHECK_CMD -ErrorAction SilentlyContinue\n"
    "$__epilogue = @'\n"
    "$__ok = $?\n"
    "if ($null -ne $global:LASTEXITCODE) { exit $global:LASTEXITCODE }\n"
    "if (-not $__ok) { exit 1 }\n"
    "exit 0\n"
    "'@\n"
    ". ([scriptblock]::Create($__src + \"`n\" + $__epilogue))"
)


def _validate_powershell_command(command):
    """Allow only zero or more assignments followed by a single PowerShell pipeline."""
    if os.name != "nt":
        return
    env = stripped_env()
    env["ORCHESTRATOR_CHECK_CMD"] = command
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_VALIDATOR],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    if result.returncode != 0:
        raise Failure("unsupported_compound_powershell", "Allow only assignments followed by one pipeline.")


def sandbox_shell_command(command):
    if os.name == "nt":
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_BOOTSTRAP]
    return ["/bin/sh", "-c", "set -e\n(set -o pipefail 2>/dev/null) && set -o pipefail\n" + command]


def run_sandbox_command(work, command, tools=(), environments=(), timeout=DEFAULT_TIMEOUT, readonly=False,
                        output_file=None):
    """Execute one approved host check inside codex sandbox with network off and no API key."""
    binary = codex_binary()
    _validate_powershell_command(command)
    work = Path(work).resolve()
    mount_tools = []
    copied_bin = []
    for item in tools:
        path = Path(item).resolve(strict=True)
        if path.name.lower() == "node_modules":
            dest = work / "node_modules"
            copy_node_modules_safe(path, dest)
            if (dest / ".bin").is_dir():
                copied_bin.append(str(dest / ".bin"))
        else:
            mount_tools.append(path)
    with tempfile.TemporaryDirectory(prefix="host-check-home-") as home_dir:
        home = Path(home_dir).resolve()
        config = worker_config(work, readonly, tuple(mount_tools), None, binary, env_paths=environments)
        if os.name == "nt":
            config.extend(["-c", "shell_environment_policy.set.ORCHESTRATOR_CHECK_CMD=" + json.dumps(command, ensure_ascii=False)])
        if copied_bin:
            for i, arg in enumerate(config):
                if arg.startswith("shell_environment_policy.set.PATH="):
                    current_path = json.loads(arg.split("=", 1)[1])
                    config[i] = "shell_environment_policy.set.PATH=" + json.dumps(
                        os.pathsep.join([*copied_bin, current_path]), ensure_ascii=False)
                    break
        args = [binary, "--no-daemon", "sandbox", "-P", "worker", "-C", str(work),
                *config, "--", *sandbox_shell_command(command)]
        env = isolated_env(home, with_key=False)
        tail = _BoundedTail()
        def drain(stream):
            with stream:
                while chunk := stream.read(4096):
                    tail.feed(chunk)
        started = time.monotonic()
        try:
            child = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     start_new_session=os.name != "nt")
        except OSError:
            raise Failure("sandbox_unavailable", dict(reason="sandbox_launch_failed")) from None
        readers = [threading.Thread(target=drain, args=(stream,), daemon=True)
                   for stream in (child.stdout, child.stderr)]
        for thread in readers:
            thread.start()
        try:
            returncode = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(child)
            child.wait()
            for thread in readers:
                thread.join(5)
            raise Failure("host_check_timeout", dict(timeout_s=timeout)) from None
        for thread in readers:
            thread.join(5)
        elapsed = round(time.monotonic() - started, 4)
    raw_bytes, truncated, counters = tail.finalize()
    raw = redact_secrets(_decode_output_bytes(raw_bytes, oem=tail.oem))
    if output_file is not None:
        out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw.encode("utf-8")[-MAX_OUTPUT_TAIL_BYTES:])
    reason = mxc_reason(raw) if returncode != 0 else None
    if reason:
        raise Failure("sandbox_unavailable", dict(reason=reason, exit_code=returncode))
    sandbox_name = "mxc" if os.name == "nt" else "codex"
    summary = f"exit_code={returncode} ({sandbox_name}, {elapsed}s)"
    if returncode != 0:
        nonempty = [line.strip() for line in raw.splitlines() if line.strip()
                    and not line.startswith("WARNING: proceeding, even though we could not create PATH aliases:")]
        if nonempty:
            snippet = " | ".join(nonempty[-5:])[-400:]
            summary = f"{summary}: {snippet}"
    result = dict(exit_code=returncode, seconds=elapsed, summary=summary, sandbox=sandbox_name,
                  output_truncated=truncated)
    result.update(counters)
    return result


def probe_mxc(readonly=False, tools=(), timeout=PROBE_TIMEOUT):
    """Run a local marker command in an empty worker workspace. Never start exec or use a key."""
    if os.name != "nt":
        return {"status": "not_applicable"}
    binary = codex_binary()
    with tempfile.TemporaryDirectory(prefix="mxc-probe-") as directory:
        root = Path(directory).resolve()
        work, home = root / "work", root / "home"
        work.mkdir()
        home.mkdir()
        helper = None
        if not readonly:
            helper = root / "tools"
            helper.mkdir()
        config = worker_config(work, readonly, tools, helper, binary)
        return run_probe(binary, work, home, config, min(timeout, PROBE_TIMEOUT))


def run_probe(binary, work, home, config, timeout):
    marker = "mxc-" + secrets.token_hex(16)
    shell = os.path.join(os.environ["SYSTEMROOT"], "System32", "cmd.exe")
    args = [binary, "--no-daemon", "sandbox", "-P", "worker", "-C", str(work),
            *config, "--", shell, "/d", "/c", "echo", marker]
    detail = dict(source="mxc_probe", phase="preflight", partial=False)
    try:
        result = subprocess.run(args, cwd=work, env=isolated_env(home, with_key=False),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        detail["reason"] = "mxc_probe_timeout"
    except OSError:
        detail["reason"] = "mxc_launch_failed"
    else:
        if result.returncode == 0 and result.stdout.strip() == marker.encode():
            return dict(status="passed", sandbox="mxc")
        message = (result.stderr + b"\n" + result.stdout).decode("utf-8", "replace")
        detail.update(exit_code=result.returncode, reason=mxc_reason(message) or "mxc_probe_failed")
    raise Failure("sandbox", detail)


def arguments(work, info, effort, readonly=False, tools=(), base_url=None, helper=None):
    binary = codex_binary()
    args = [binary, "--no-daemon", "-a", "never", "exec", "--strict-config",
            "--ignore-user-config", "--no-subagents", "--ephemeral", "--skip-git-repo-check",
            "--json", "-m", info["model"], "-C", str(work)]
    for feature in ("multi_agent_v2", "plugins", "hooks", "view_image", "goals",
                    "image_generation", "defer_async_user_messaging", "send_message_to_user_async"):
        args.extend(["--disable", feature])
    settings = {
        "approval_policy": "never", "web_search": "disabled", "skills.bundled.enabled": False,
        "model_provider": "openrouter", "model_providers.openrouter.name": "OpenRouter",
        "model_providers.openrouter.base_url": base_url or API, "model_providers.openrouter.env_key": KEY,
        "model_providers.openrouter.wire_api": "responses",
        "model_providers.openrouter.supports_websockets": False,
        "model_providers.openrouter.request_max_retries": 0,
        "model_providers.openrouter.stream_max_retries": 0,
    }
    if effort is not None:
        settings["model_reasoning_effort"] = effort
    if info.get("context"):
        settings["model_context_window"] = int(info["context"])
    for key, value in settings.items():
        args.extend(["-c", key + "=" + json.dumps(value, ensure_ascii=False)])
    return args + worker_config(work, readonly, tools, helper, binary) + ["-"]


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class CommandCounts:
    def __init__(self):
        self.seen = set()
        self.previous = None
        self.count = self.repeated = self.consecutive = self.longest = 0

    def observe(self, item, stats):
        command = (item.get("command") or "").strip()
        self.count += 1
        self.repeated += int(command in self.seen)
        if command:
            self.seen.add(command)
        self.consecutive = self.consecutive + 1 if command and command == self.previous else 1
        self.previous = command
        self.longest = max(self.longest, self.consecutive)
        stats.update(commands=self.count, repeated_commands=self.repeated,
                     max_consecutive_repeats=self.longest, possible_command_loop=self.longest >= 5)


def collect_events(stream, lines, durations, stats):
    starts = {}
    counts = CommandCounts()
    elapsed = 0.0
    with stream as source:
        for line in source:
            now = time.monotonic()
            lines.append(line)
            try:
                event = json.loads(line)
                stats["last_cli_event_at"] = utc_now()
                item = event["item"]
                if item["type"] != "command_execution":
                    continue
                if event["type"] == "item.completed":
                    counts.observe(item, stats)
                key = item["id"]
                if event["type"] == "item.started":
                    starts[key] = now
                elif event["type"] == "item.completed" and key in starts:
                    durations.append(now - starts.pop(key))
                    elapsed += durations[-1]
                    stats.update(command_seconds=round(elapsed, 4), timed_commands=len(durations))
                stats["active_commands"] = len(starts)
            except (KeyError, ValueError, TypeError, AttributeError):
                continue


def process(args, prompt, work, env, timeout, stats=None, *, budget_guard=None):
    with subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=os.name != "nt") as child:
        if stats is not None:
            stats["cli_started"] = True
        # Timestamp JSONL on receipt. communicate still drains stderr and enforces the deadline.
        lines, durations = [], []
        reader = threading.Thread(target=collect_events, daemon=True,
                                  args=(child.stdout, lines, durations, stats if stats is not None else {}))
        child.stdout = None
        reader.start()
        def kill_tree():
            _kill_process_tree(child)

        # An Exec session has no reliable interactive control channel. On a
        # pause allow already-running local steps to flush the checkpoint, then
        # stop the process tree even when CLI stdin/stdout or a model stream stalls.
        finished = threading.Event()
        interrupter = None
        if budget_guard is not None:
            def cancel_budget():
                while not finished.is_set():
                    if budget_guard.paused.wait(.1):
                        left = max(0, budget_guard.pause_at + budget_guard.grace - time.monotonic())
                        if not finished.wait(left) and child.poll() is None:
                            kill_tree()
                        return
            interrupter = threading.Thread(target=cancel_budget, daemon=True)
            interrupter.start()
        try:
            _, stderr = child.communicate(prompt.encode(), timeout=timeout)
        except (KeyboardInterrupt, subprocess.TimeoutExpired) as exc:
            kill_tree()
            child.wait()
            reader.join(5)
            error = Failure("cancelled" if isinstance(exc, KeyboardInterrupt) else "timeout")
            if budget_guard is not None and budget_guard.detail is not None and not isinstance(exc, KeyboardInterrupt):
                error = Failure("budget_pause", budget_guard.detail.copy())
            error.metrics = interrupted_checks(b"".join(lines))
            error.metrics.update(command_seconds=round(sum(durations), 4), timed_commands=len(durations))
            raise error from None
        finally:
            finished.set()
            if interrupter:
                interrupter.join()
        reader.join(5)
        if budget_guard is not None and budget_guard.detail is not None:
            error = Failure("budget_pause", budget_guard.detail.copy())
            error.metrics = interrupted_checks(b"".join(lines))
            error.metrics.update(command_seconds=round(sum(durations), 4), timed_commands=len(durations))
            raise error
        if reader.is_alive():
            raise Failure("incomplete_stream")
        return child.returncode, b"".join(lines), stderr, durations


def extract_report(text):
    """Allow commentary and fences, but never choose between conflicting objects."""
    decoder = json.JSONDecoder()
    candidates = []
    pos = 0
    while (start := text.find("{", pos)) >= 0:
        try:
            obj, pos = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj, dict) and "status" in obj and "done" in obj:
            candidates.append(obj)
    if len(candidates) != 1:
        raise ValueError
    return candidates[0]


def key_usage():
    # Key-wide counter only. Never send credentials to a test server or redirect.
    if API != "https://openrouter.ai/api/v1":
        return None
    conn = http.client.HTTPSConnection("openrouter.ai", timeout=4)
    try:
        conn.request("GET", "/api/v1/key", headers={"Authorization": "Bearer " + os.environ[KEY]})
        response = conn.getresponse()
        if response.status == 200:
            value = json.load(response)["data"]["usage"]
            if isinstance(value, (float, int)) and value >= 0:
                return value
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


COMMAND_HEAD = re.compile(
    r"""(?P<call>&\s*)?(?P<exe>'[^']*'|"[^"]*"|[^\s"';&|]+)(?:\s+(?P<args>.*))?""", re.S)
SHELL_SCRIPT = re.compile(r"(?:-\S+\s+)*?-(?:command|[cl]+)\s+(.+)", re.I | re.S)
# Skip quoted strings, PowerShell here-strings, escapes, and comments when splitting statements.
SHELL_BOUNDARY = re.compile(
    r"""@(['"])(?=\r?\n).*?^\1@
    | '(?:''|[^'])*'
    | "(?:[\\`].|[^"\\`])*"
    | [\\`][;&|]
    | (?<!\S)\#[^\r\n]*
    | (?P<sep>[;\n]|&&|\|+|(?<![<>])&)""",
    re.M | re.S | re.X)
BUILD_CHECK = re.compile(
    r"(?:(?:pio|platformio)\s+run|make|ninja|(?:[\w.+-]+-)?(?:gcc|g\+\+)|clang\+*|"
    r"go\s+build|cargo\s+(?:build|check)|cmake\s+--build|dotnet\s+build|add-type|npm\s+run\s+build)(?=\s|$)")
TEST_CHECK = re.compile(
    r"(?:(?:python[3.0-9]*|py)(?:\s+-[beiopsux]+)*\s+"
    r"(?:-m\s+(?P<module>unittest|pytest)|(?P<script>[\w./\\-]*test[\w.-]*\.py))|"
    r"pytest|ctest|go\s+test|(?:npm|pnpm|yarn)\s+run\s+test|"
    r"(?:npm|cargo|dotnet|pio|platformio)\s+test|mvnw?(?=\s|$)|(?P<ps_script>test[\w.-]*\.ps1))(?=\s|$)")
PYTEST_INFO = re.compile(r"(?:^|\s)(?:--collect-only|--co|--version|--help|-h|-V)(?=\s|$)")
_COMMON_INFO_FLAGS = {"--version", "--help", "-h", "--dry-run"}
_NON_BUILD_TARGETS = {
    "clean", "distclean", "mrproper", "realclean", "clobber", "mostlyclean",
    "uninstall", "help", "usage", "version", "info", "list", "tags", "ctags", "etags", "cscope",
}
_MAKE_VALUE_OPTS = {
    "-C", "-f", "-I", "-o", "-W", "-l", "--directory", "--file", "--makefile",
    "--include-dir", "--old-file", "--assume-old", "--what-if", "--new-file", "--assume-new",
}
_MVN_VALUE_OPTS = {
    "-f", "--file", "-s", "--settings", "-gs", "--global-settings",
    "-t", "--toolchains", "-gt", "--global-toolchains", "-l", "--log-file",
    "-pl", "--projects", "-rf", "--resume-from", "-D", "--define", "-P", "--activate-profiles", "-T", "--threads",
}
_MVN_SKIP_DEFINES = {"-DskipTests", "-DskipTests=true", "-Dmaven.test.skip", "-Dmaven.test.skip=true"}
_NINJA_VALUE_OPTS = {"-C", "-f", "-j", "-k", "-l", "-d", "-w"}
_SOURCE_OR_OBJ_EXT = (".c", ".cc", ".cpp", ".cxx", ".s", ".o", ".obj")
LITERAL_PATH = re.compile(r"""(?:'[^']*'|"[^"$`]*")""")


def _is_non_build_target(target):
    low = target.lower()
    return low in _NON_BUILD_TARGETS or bool(re.fullmatch(r"(?:clean[-_].+|.+[-_]clean)", low))


def _target_flag_values(tokens):
    targets = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-t", "--target") and i + 1 < len(tokens):
            targets.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--target="):
            targets.append(tok.split("=", 1)[1])
        i += 1
    return targets


def _is_non_build_invocation(kind, tool, args):
    if tool == "pytest" and PYTEST_INFO.search(args):
        return True
    try:
        tokens = shlex.split(args, posix=True)
    except ValueError:
        tokens = args.split()
    if any(tok in _COMMON_INFO_FLAGS for tok in tokens):
        return True
    if tool in ("make", "ninja"):
        skip_next = False
        targets = []
        for idx, tok in enumerate(tokens):
            if skip_next:
                skip_next = False
                continue
            if tool == "ninja" and (tok == "-t" or tok.startswith("-t")):
                return True
            if tok in (("-n", "--just-print", "--recon", "-v", "-p", "--print-data-base",
                        "-q", "--question", "-t", "--touch") if tool == "make" else ("-n",)):
                return True
            if tool == "make" and tok == "-j":
                if idx + 1 < len(tokens) and tokens[idx + 1].isdigit():
                    skip_next = True
                continue
            if tok in (_MAKE_VALUE_OPTS if tool == "make" else _NINJA_VALUE_OPTS):
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            if tool == "make" and "=" in tok:
                continue
            targets.append(tok)
        return bool(targets) and all(_is_non_build_target(t) for t in targets)
    if tool == "gcc" or tool == "g++" or tool.endswith(("-gcc", "-g++")) or tool.startswith("clang"):
        if any(tok in ("--target-help", "-dumpversion", "-dumpfullversion", "-dumpmachine",
                       "-dumpspecs", "-E", "-M", "-MM") or tok.startswith("-print-") for tok in tokens):
            return True
        has_input = any(not tok.startswith("-") and tok.lower().endswith(_SOURCE_OR_OBJ_EXT) for tok in tokens)
        if "-v" in tokens and not has_input:
            return True
    if tool == "cargo":
        pre_sep = tokens[:tokens.index("--")] if "--" in tokens else tokens
        if "-V" in pre_sep or "--list" in pre_sep or (kind == "test" and "--no-run" in pre_sep):
            return True
    if tool in ("mvn", "mvnw"):
        if any(tok in ("-v", "-emp", "--encrypt-master-password", "-ep", "--encrypt-password")
               or tok in _MVN_SKIP_DEFINES for tok in tokens):
            return True
        skip_next = False
        goals = []
        for idx, tok in enumerate(tokens):
            if skip_next:
                skip_next = False
                continue
            if tok in ("-D", "--define") and idx + 1 < len(tokens):
                if tokens[idx + 1] in ("skipTests", "skipTests=true", "maven.test.skip", "maven.test.skip=true"):
                    return True
                skip_next = True
                continue
            if tok in _MVN_VALUE_OPTS:
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            goals.append(tok)
        return not any(g in ("test", "verify", "surefire:test", "failsafe:integration-test") for g in goals)
    if tool == "go":
        if "-n" in tokens or (kind == "test" and ("-list" in tokens or "-c" in tokens)):
            return True
    if tool == "ctest" and any(tok in ("-N", "--show-only") for tok in tokens):
        return True
    if tool in ("npm", "pnpm", "yarn") and "-v" in tokens:
        return True
    if tool == "cmake":
        targets = _target_flag_values(tokens)
        if targets and all(_is_non_build_target(t) for t in targets):
            return True
    if tool in ("pio", "platformio"):
        targets = _target_flag_values(tokens)
        if targets and all(_is_non_build_target(t) or t.lower() in ("nobuild", "size", "compiledb", "checkprogsize")
                           for t in targets):
            return True
    return False


def executable_name(token):
    return PureWindowsPath(token.strip("'\"")).name.lower().removesuffix(".exe")


def verification_commands(command, shape=None):
    script = command.strip()
    head = COMMAND_HEAD.fullmatch(script)
    shell = executable_name(head["exe"]) if head else ""
    powershell = shell in ("powershell", "pwsh")
    if powershell or shell in ("bash", "sh", "zsh", "dash"):
        wrapper = SHELL_SCRIPT.fullmatch(head["args"] or "")
        if wrapper:
            script = wrapper[1].strip()
            # Codex renders argv with POSIX quoting even for pwsh.exe. Adjacent
            # single/double quoted fragments encode ONE argument to -Command.
            # Decode only that layer. PowerShell syntax inside must stay intact.
            if re.fullmatch(r"'(?:[^']|'')*'", script):
                script = script[1:-1].replace("''", "'")
            elif powershell and re.fullmatch(r'"(?:[^"]|`")*"', script) and '`"' in script:
                script = script[1:-1].replace('`"', '"')
            elif script.startswith(("'", '"')):
                try:
                    parts = shlex.split(script)
                    if len(parts) == 1:
                        script = parts[0]
                    elif powershell and parts and all(re.fullmatch(r"[\w./:\\=+-]+", arg) for arg in parts):
                        # -Command joins separate literal argv tokens. Reject operators and expansion.
                        script = " ".join(parts)
                    else:
                        if shape is not None:
                            shape.update(argc=len(parts), quoting_error=False, powershell=powershell,
                                         operator=bool(re.search(r"[;|&<>]", script)), expansion="$" in script)
                        return [], "ambiguous_shell_arguments"
                except ValueError:
                    if shape is not None:
                        shape.update(argc=None, quoting_error=True, powershell=powershell)
                    return [], "ambiguous_shell_arguments"

    start = 0
    statements = []
    uses_shell_operator = False
    for boundary in SHELL_BOUNDARY.finditer(script):
        separator = boundary["sep"]
        if not separator:
            continue
        statement = script[start:boundary.start()].strip()
        if separator == "&" and not statement:
            continue  # PowerShell call operator at the start of a statement.
        if statement and not statement.startswith("#"):
            statements.append(statement)
        uses_shell_operator |= separator not in (";", "\n")
        start = boundary.end()
    statement = script[start:].strip()
    if statement and not statement.startswith("#"):
        statements.append(statement)

    checks = []
    literal_paths = {}
    last_check = None
    unresolved = False
    for index, statement in enumerate(statements):
        assignment = re.fullmatch(r"\$(\w+)\s*=\s*(.+)", statement, re.S)
        if assignment:
            value = assignment[2]
            literal_paths[assignment[1].lower()] = value if LITERAL_PATH.fullmatch(value) else ""
            continue
        head = COMMAND_HEAD.fullmatch(statement)
        if not head:
            continue
        token = head["exe"]
        if head["call"] and token.startswith("$"):
            token = literal_paths.get(token[1:].lower(), "")
        elif powershell and not head["call"] and token.startswith(("'", '"')):
            continue
        tool = executable_name(token)
        args = head["args"] or ""
        invocation = f"{tool} {args.lower()}"
        if not tool and head["call"] and re.match(r"(?:-[beiopsux]+\s+)*-m\s+pytest(?=\s|$)", args, re.I):
            unresolved = True
            checks.append(("test", "pytest"))
        elif check := TEST_CHECK.match(invocation):
            check_tool = check["module"] or ("test_script" if check["script"] or check["ps_script"] else tool)
            if _is_non_build_invocation("test", check_tool, args):
                continue
            checks.append(("test", check_tool))
        elif BUILD_CHECK.match(invocation):
            if _is_non_build_invocation("build", tool, args):
                continue
            checks.append(("build", tool))
        else:
            continue
        last_check = index

    # Only a final check (optionally forwarding its native status) owns the exit code.
    if not checks:
        return [], None
    tail = statements[last_check + 1:]
    forwards_exit = (len(tail) == 1 and (powershell or statements[last_check].startswith("&"))
                     and re.fullmatch(r"exit\s+\$LASTEXITCODE", tail[0], re.I))
    if len(checks) != 1 or uses_shell_operator or (tail and not forwards_exit):
        return checks, "combined_command"
    if unresolved:
        return checks, "unresolved_executable"
    return checks, None


def failure_kind(output, exit_code, checks):
    if exit_code is None:
        return "missing_exit_code"
    for pattern, kind in [
        (r"plugin already registered|already registered under a different name", "duplicate_plugin"),
        (r"ModuleNotFoundError|ImportError|No module named", "missing_dependency"),
        (r"PermissionError|access (?:is )?denied|отказано в доступе", "access_denied"),
        (r"CommandNotFoundException|command not found|not recognized as", "command_not_found"),
        (r"ParserError|SyntaxError|Unexpected token", "syntax_error"),
        (r"timed out|timeout", "timeout"),
        (r"FileNotFoundError|cannot find path|no such file", "missing_path"),
    ]:
        if re.search(pattern, output, re.I):
            return kind
    if len(checks) == 1:
        kind, tool = checks[0]
        if tool == "pytest" and exit_code == 5:
            return "no_tests_collected"
        return kind + "_failed"
    return "nonzero_exit"


def evidence(item, stats, latest):
    if item.get("type") != "command_execution":
        return
    stats["commands"] += 1
    exit_code = item.get("exit_code")
    if type(exit_code) is not int:
        exit_code = None
    successful = exit_code == 0
    stats["successful_commands"] += int(successful)
    command = (item.get("command") or "").strip()
    output = item.get("aggregated_output") or ""
    platform_error = None
    if not successful:
        if reason := mxc_reason(output):
            platform_error = stats["tool_error"] = reason
        elif re.search(r"DLL relocation|перемещение системной DLL|system cannot execute the specified program",
                       output, re.I):
            platform_error = stats["tool_error"] = "windows_executable_incompatible"
        elif re.search(r"\bNtCreateDirectoryObject\b[^\r\n]*\b0xC0000022\b", output, re.I):
            platform_error = "windows_msys_access_denied"
    shape = {}
    checks, reason = verification_commands(command, shape)
    if shape:
        stats.setdefault("shell_shapes", []).append(dict(shape, command_index=stats["commands"]))
    if not successful:
        category = platform_error or failure_kind(output, exit_code, checks)
        counts = stats.setdefault("command_failures", {})
        counts[category] = counts.get(category, 0) + 1
    if platform_error == "windows_msys_access_denied":
        stats["tool_error"] = platform_error
        # A patch failure is an editing problem, not a required test.
        if checks or re.search(r"\bbash(?:\.exe)?['\"]?\s+-n\b", command, re.I):
            for kind, tool in checks or [("other", "bash")]:
                key = f"msys.{tool}.{stats['commands']}"
                stats.setdefault("msys_checks", {})[key] = "tests" if kind == "test" else kind
    if reason and not checks:
        stats.setdefault("command_diagnostics", []).append(
            dict(command_index=stats["commands"], reason=reason, command_exit_code=exit_code))
    for index, (kind, tool) in enumerate(checks):
        result = dict(command_index=stats["commands"], kind=kind, tool=tool,
                      exit_code=None if reason else exit_code)
        if reason or exit_code is None:
            result.update(status="unverified", reason=reason or "missing_exit_code")
            if reason:
                result["command_exit_code"] = exit_code
        else:
            failed = not successful or re.search(r"\[FAILED\]|\*\*\* .*Error \d", output)
            result["status"] = "failed" if failed else "passed"
            if platform_error:
                result["reason"] = platform_error
        # Keep the original command in memory only to associate exact retries.
        key = (command, index)
        if previous := latest.get(key):
            previous["superseded_by"] = result["command_index"]
        latest[key] = result
        stats["check_results"].append(result)


def interrupted_checks(stdout):
    """Keep only completed commands for diagnosis. A timeout cannot confirm a report."""
    stats = dict(commands=0, successful_commands=0, check_results=[], build_evidence=False, test_evidence=False)
    latest = {}
    counts = CommandCounts()
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
            if event.get("type") == "item.completed":
                evidence(event["item"], stats, latest)
                if event["item"]["type"] == "command_execution":
                    counts.observe(event["item"], stats)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # The last event may be truncated.
    return stats


def interpret(code, stdout, stderr, stats):
    # Raw output may contain source, command output and credentials. Never forward diagnostics.
    stats.pop("command_diagnostics", None)
    stats.pop("shell_shapes", None)
    stats["command_failures"] = {}
    stats.update(exit_code=code, commands=0, successful_commands=0, check_results=[],
                 build_evidence=False, test_evidence=False)
    latest = {}
    messages = [stderr.decode("utf-8", "replace")]
    counts = CommandCounts()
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
            if kind == "item.completed":
                evidence(item, stats, latest)
                if item["type"] == "command_execution":
                    counts.observe(item, stats)
            if item["type"] in ("command_execution", "file_change", "mcp_tool_call"):
                ran_tools = True
            if item["type"] == "agent_message" and kind == "item.completed":
                last = item["text"]
        if kind == "turn.completed":
            completed = event.get("usage") or {}
    for kind in ("build", "test"):
        statuses = {check["status"] for check in latest.values() if check["kind"] == kind}
        stats[kind + "_evidence"] = statuses == {"passed"}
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
        delay = match.group(1) if match else None
        retry_at = re.search(r"Try again at (.{19}) UTC", message)
        if retry_at and not delay:
            import calendar
            try:
                when = time.strptime(retry_at.group(1), "%Y-%m-%d %H:%M:%S")
                delay = str(max(0, int(calendar.timegm(when) - time.time()) + 1))
            except ValueError:
                pass
        found = re.search(r"(?:\bHTTP(?:/\d(?:\.\d)?)?|\bstatus(?: code)?|^)\s*[:=]?\s*([45]\d\d)\b",
                          message, re.I | re.M)
        http = int(found[1]) if found else None
        if http is None and (stats.get("http_status") or 0) >= 400:
            http = stats["http_status"]
        mxc = mxc_reason(message)
        category = classify(str(http)) if not mxc and http and http >= 400 else classify(message)
        # Allow-list summaries only. Neither paths, free text nor response bodies are safe.
        reason = mxc or network_reason(message) or next((label for pattern, label in [
            (r"context length|context window", "context_limit"),
            (r"invalid json|failed to parse", "invalid_response"),
            (r"permission denied|access is denied", "access_denied"),
            (r"stream ended|stream closed", "stream_ended"),
        ] if re.search(pattern, message, re.I)), category)
        detail = dict(source="cli", category=category, http_status=http, reason=reason,
                      message=f"CLI exit {code}: {reason}", exit_code=code, partial=ran_tools or last is not None)
        stats["cli_diagnostic"] = detail
        if mxc:
            detail["phase"] = "cli"
        if "requests_started" not in stats:
            stats["http_status"] = http
        if category == "network":
            detail = dict(source="cli", reason=network_reason(message), exit_code=code,
                          partial=ran_tools or last is not None)
        error = Failure(category, detail, delay=delay)
        error.partial = ran_tools or last is not None
        raise error
    if not last or completed is None:
        raise Failure("missing_result")
    if contains_secret(last):
        raise Failure("secret_in_result")
    try:
        report = extract_report(last)
        if not isinstance(report, dict) or report["status"] not in ("done", "blocked", "partial"):
            raise ValueError
        if not isinstance(report["summary"], str):
            raise ValueError
        for key in ("build", "tests"):
            if report[key] not in ("passed", "failed", "skipped"):
                raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Failure("invalid_report") from None
    return {k: report.get(k) for k in ("status", "done", "summary", "build", "tests")}


_SAFE_BALANCE_ERRORS = {
    "missing_key", "invalid_key", "redirect_refused", "access_denied", "rate_limited",
    "provider_unavailable", "timeout", "network_error", "invalid_response", "response_too_large",
}


def _load_balance_module():
    source = (Path(__file__).resolve().parents[2] / "openrouter-key-balance" /
              "scripts" / "check_balance.py")
    spec = importlib.util.spec_from_file_location("_orchestrator_key_balance", source)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    return reader


# The manual skill and the guard share a host-owned, fixed HTTPS reader.
# Never import a module from the project being executed or put either key into the CLI.
def _key_observation(timeout=10):
    try:
        reader = _load_balance_module()
        try:
            return reader.read_key_budget(timeout=timeout), None
        except reader.BalanceError as exc:
            code = str(exc)
            return None, code if code in _SAFE_BALANCE_ERRORS else "balance_unavailable"
    except (OSError, ImportError, AttributeError, ValueError):
        return None, "balance_unavailable"


def _credits_observation(timeout=10):
    used_management_key = bool(os.environ.get(MANAGEMENT_KEY))
    try:
        reader = _load_balance_module()
        try:
            credits, used_management_key = reader.read_credits(timeout=timeout)
            return credits, None, used_management_key
        except reader.BalanceError as exc:
            code = str(exc)
            return None, code if code in _SAFE_BALANCE_ERRORS else "balance_unavailable", used_management_key
    except (OSError, ImportError, AttributeError, ValueError):
        return None, "balance_unavailable", used_management_key


_SOURCE_LABELS = {
    "account_balance": "Account balance",
    "key_limit": "API key limit remaining",
    "effective_budget": "Effective budget remaining",
}


def _format_pause_message(reason, source, remaining, reserve, message=None):
    if message:
        return message
    label = _SOURCE_LABELS.get(source, "Budget")
    if reason == "reserve_reached" and remaining is not None:
        return f"{label} is {remaining} USD (reserve: {reserve} USD)."
    if source and reason in TRANSIENT_BALANCE_ERRORS:
        return f"{label} could not be verified ({reason})."
    return f"Budget guard paused ({reason})."


def _credits_warning(used_management_key):
    if used_management_key:
        return dict(
            code="management_key_rejected",
            message=(
                "Account balance is not monitored: OPENROUTER_MANAGEMENT_KEY is set, "
                "but GET /api/v1/credits returned access denied (401/403). Verify it is "
                "an account-level management key (not workspace-scoped) and has not expired."
            ),
        )
    return dict(
        code="management_key_missing",
        message=(
            "Account balance is not monitored: OPENROUTER_MANAGEMENT_KEY is not set, "
            "and OPENROUTER_API_KEY was denied access to GET /api/v1/credits (401/403). "
            "Set OPENROUTER_MANAGEMENT_KEY (account-level) to monitor account balance."
        ),
    )


def parse_limit_error(body):
    try:
        obj = json.loads(body.decode("utf-8"))
        metadata = obj["error"]["metadata"]
        if not isinstance(metadata, dict):
            return None, None
        source = metadata.get("limit_source")
        reason = metadata.get("reason")
        return (source if isinstance(source, str) else None,
                reason if isinstance(reason, str) else None)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None, None


def _parse_retry_after(value):
    if value is None or not str(value).strip():
        return DEFAULT_IN_FLIGHT_WAIT_S
    text = str(value).strip()
    if re.fullmatch(r"[0-9]+", text):
        return float(int(text))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _read_bounded_body(response, limit=MAX_ERROR_BYTES):
    raw = response.read(limit + 1)
    if not isinstance(raw, (bytes, bytearray)):
        return b"", False
    return bytes(raw), len(raw) > limit


class BudgetGuard:
    """One external attempt only. Terminal decisions latch; a later resume uses a new guard."""
    observation_timeout = 12.0
    retry_wait = 0.25

    def __init__(self, config, stats=None, *, budget_state=None):
        if not isinstance(config, dict):
            raise Failure("invalid_budget")
        try:
            raw = config["reserve_usd"]
            if not isinstance(raw, (str, int, Decimal)) or isinstance(raw, bool):
                raise ValueError
            self.reserve = Decimal(raw)
            if not self.reserve.is_finite() or self.reserve <= 0:
                raise ValueError
        except (KeyError, ArithmeticError, ValueError):
            raise Failure("invalid_budget") from None
        self.interval = config.get("poll_seconds", 60)
        self.grace = config.get("grace_seconds", 5)
        if (type(self.interval) is not int or not 1 <= self.interval <= 3600 or
                type(self.grace) is not int or not 0 <= self.grace <= 60):
            raise Failure("invalid_budget")
        self.stats = stats if stats is not None else {}
        if budget_state is None:
            budget_state = getattr(_BUDGET_SESSION, "state", None)
        self.budget_state = budget_state if budget_state is not None else {}
        self.budget_state.setdefault("credits_disabled", False)
        self.budget_state.setdefault("credits_warning", None)
        if self.budget_state["credits_warning"] is not None:
            warning = self.budget_state["credits_warning"]
            self.stats.setdefault("credits_warning", warning)
            warnings = self.stats.setdefault("budget_warnings", [])
            if not any(item.get("code") == warning["code"] for item in warnings):
                warnings.append(warning)
        self.admission = threading.Lock()
        self.dispatch = threading.Lock()  # terminal latch vs. the actual bounded POST write
        self.state = threading.Lock()
        self.done = threading.Event()
        self.paused = threading.Event()
        self._wake = threading.Event()
        self.pause_at = self.detail = None
        self.sockets = {}

    def _record_credits_warning(self, used_management_key):
        warning = self.budget_state.get("credits_warning")
        first = warning is None
        if first:
            warning = _credits_warning(used_management_key)
            self.budget_state["credits_warning"] = warning
        self.budget_state["credits_disabled"] = True
        self.stats["credits_warning"] = warning
        warnings = self.stats.setdefault("budget_warnings", [])
        if not any(item.get("code") == warning["code"] for item in warnings):
            warnings.append(warning)
        if first and not self.budget_state.get("credits_warned_log"):
            self.budget_state["credits_warned_log"] = True
            logging.getLogger("progress").warning(warning["message"])
        return warning

    def trip(self, reason, remaining=None, *, source=None, limit_source=None, message=None, error_reason=None):
        # Never wait for balance reads or response streaming to latch a 402/403 pause.
        with self.dispatch:
            if self.detail is None:
                remaining_text = None if remaining is None else str(remaining)
                detail = {
                    "reason": reason,
                    "reserve_usd": str(self.reserve),
                    "remaining_usd": remaining_text,
                    "message": _format_pause_message(reason, source, remaining_text, self.reserve, message),
                }
                if source is not None:
                    detail["source"] = source
                if limit_source is not None:
                    detail["limit_source"] = limit_source
                if error_reason is not None:
                    detail["error_reason"] = error_reason
                if self.budget_state.get("credits_warning") is not None:
                    detail["credits_warning"] = self.budget_state["credits_warning"]
                self.detail = detail
                self.pause_at = time.monotonic()
                self.paused.set()
                self._wake.set()
                self.stats.update(phase="budget_pause_grace", budget_checkpoint_requested_at=utc_now())
        return Failure("budget_pause", self.detail.copy())

    def raise_if_paused(self):
        if self.detail is not None:
            raise Failure("budget_pause", self.detail.copy())

    def wait_interruptible(self, seconds):
        """Wait at least `seconds` unless paused or stopped. Return True if interrupted."""
        if seconds <= 0:
            return self.paused.is_set() or self.done.is_set()
        target = time.monotonic() + seconds
        while True:
            if self.paused.is_set() or self.done.is_set():
                return True
            left = target - time.monotonic()
            if left <= 0:
                return False
            self._wake.wait(left)

    def _run_observations(self, *, check_key, check_credits):
        deadline = time.monotonic() + self.observation_timeout
        if self.observation_timeout > 1.0:
            req_timeout = min(10.0, max(0.1, self.observation_timeout - 1.0))
        else:
            req_timeout = max(0.1, self.observation_timeout)
        tasks = []
        if check_key:
            key_box = []
            def read_key():
                try:
                    key_box.append(_key_observation(timeout=req_timeout))
                except Exception:
                    key_box.append((None, "balance_unavailable"))  # no raw exception or key
            t_key = threading.Thread(target=read_key, daemon=True)
            t_key.start()
            tasks.append(("key", t_key, key_box))
        if check_credits:
            credits_box = []
            def read_credits():
                try:
                    credits_box.append(_credits_observation(timeout=req_timeout))
                except Exception:
                    credits_box.append((None, "balance_unavailable", bool(os.environ.get(MANAGEMENT_KEY))))
            t_credits = threading.Thread(target=read_credits, daemon=True)
            t_credits.start()
            tasks.append(("credits", t_credits, credits_box))
        for _, thread, _ in tasks:
            thread.join(max(0.0, deadline - time.monotonic()))
            if self.done.is_set():
                raise Failure("cancelled")
            self.raise_if_paused()
            if thread.is_alive():
                raise self.trip("observation_timeout",
                                message="Budget check timed out before OpenRouter responded.")
        results = {}
        for name, _, box in tasks:
            if not box:
                raise self.trip("observation_timeout",
                                message="Budget check timed out before OpenRouter responded.")
            results[name] = box[0]
        return results

    def inspect(self, retry):
        """Caller holds admission. No billed POST while observations are pending."""
        key_data = None
        need_key = True
        need_credits = not self.budget_state.get("credits_disabled", False)
        account_balance = None
        for n in range(2 if retry else 1):
            self.raise_if_paused()
            if self.done.is_set():
                raise Failure("cancelled")
            obs = self._run_observations(check_key=need_key, check_credits=need_credits)
            retry_key = retry_credits = False
            if "key" in obs:
                key_budget, key_err = obs["key"]
                if key_err is not None:
                    if retry and not n and key_err in TRANSIENT_BALANCE_ERRORS:
                        retry_key = True
                    else:
                        raise self.trip(key_err, source="key_limit")
                else:
                    key_data = key_budget
                    need_key = False
            if "credits" in obs:
                credits, credits_err, used_mgmt = obs["credits"]
                if credits_err == "access_denied":
                    self._record_credits_warning(used_mgmt)
                    need_credits = False
                    account_balance = None
                elif credits_err is not None:
                    if retry and not n and credits_err in TRANSIENT_BALANCE_ERRORS:
                        retry_credits = True
                    else:
                        raise self.trip(credits_err, source="account_balance")
                else:
                    account_balance = credits.balance
                    need_credits = False
            if retry_key or retry_credits:
                need_key = retry_key
                need_credits = retry_credits and not self.budget_state.get("credits_disabled", False)
                if self.done.wait(self.retry_wait):
                    raise Failure("cancelled")
                continue
            limit = key_data.limit
            limit_remaining = key_data.limit_remaining
            eff_remaining = getattr(key_data, "effective_budget_remaining", None)
            key_remaining = None if (limit is None or limit_remaining is None) else limit_remaining
            if key_remaining is None and account_balance is None:
                warning = self.budget_state.get("credits_warning")
                hint = ("OPENROUTER_MANAGEMENT_KEY was rejected by GET /api/v1/credits."
                        if warning and warning.get("code") == "management_key_rejected"
                        else "Set OPENROUTER_MANAGEMENT_KEY (account-level) or configure a spend limit on OPENROUTER_API_KEY.")
                raise self.trip(
                    "no_key_limit",
                    source="key_limit",
                    message=(
                        "API key has no spend limit and account balance could not be verified "
                        f"via GET /api/v1/credits. {hint}"
                    ),
                )
            candidates = []
            if account_balance is not None:
                candidates.append(("account_balance", account_balance))
            if key_remaining is not None:
                candidates.append(("key_limit", key_remaining))
            if eff_remaining is not None:
                candidates.append(("effective_budget", eff_remaining))
            min_source, min_value = min(candidates, key=lambda item: item[1])
            if min_value <= self.reserve:
                raise self.trip("reserve_reached", min_value, source=min_source)
            return

    def check(self, retry=False):
        with self.admission:
            self.inspect(retry)

    def send(self, conn, payload, headers, metrics, deadline):
        # Serialize fresh reads with the start of each billed request. The connection
        # uses a bounded send timeout; no lock is held while a response is streaming.
        self.raise_if_paused()
        if self.done.is_set():
            raise Failure("cancelled")
        # A slow DNS/TLS handshake does not send a billed request. Recheck the
        # key after connecting, before the POST; do not reconnect a cancelled socket.
        conn.connect()
        conn.auto_open = False
        with self.admission:
            self.inspect(True)
            # Only a POST already writing can precede a concurrent payment pause.
            # stop() uses the independent socket lock so it can interrupt that write.
            with self.dispatch:
                with self.state:
                    self.raise_if_paused()
                    if self.done.is_set() or time.monotonic() >= deadline:
                        raise Failure("cancelled")
                    index = metrics.start()
                    if index is None:
                        raise Failure("cancelled")
                    self.sockets[conn] = conn.sock
                try:
                    conn.request("POST", "/api/v1/responses", payload, headers)
                except BaseException:
                    metrics.finish(index, "request_failed")
                    self.forget(conn)
                    raise
            return index

    def forget(self, conn):
        with self.state:
            self.sockets.pop(conn, None)

    def stop(self):
        self.done.set()
        self._wake.set()
        with self.state:
            conns = list(self.sockets.items())
        for conn, sock in conns:
            try:
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
                conn.close()
            except (OSError, AttributeError):
                pass

    def watch(self):
        while not self.done.wait(self.interval):
            try:
                self.check(retry=True)
            except Failure:
                return


def check_budget(config):
    """One non-generating preflight or explicit resume check. No background monitor."""
    BudgetGuard(config).check()

def upstream(timeout):
    return http.client.HTTPSConnection("openrouter.ai", timeout=timeout)


def selected_provider(line):
    """Only trust routing metadata from the outer Responses event."""
    if not line.startswith(b"data:") or b"openrouter_metadata" not in line:
        return None
    try:
        event = json.loads(line[5:])
        if event["type"] == "response.completed":
            endpoints = event["response"]["openrouter_metadata"]["endpoints"]["available"]
            names = [e["provider"] for e in endpoints if e.get("selected") is True]
            if len(names) == 1 and isinstance(names[0], str):
                return names[0]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    return None


class RelayMetrics:
    """Finalize even when the CLI exits while an upstream socket is still blocked."""
    def __init__(self, stats, provider):
        self.stats = stats
        self.provider = provider
        self.lock = threading.Lock()
        self.active = {}
        self.closed = False
        for key in ("requests_started", "routed_requests", "routed_ok", "responses_completed", "responses_failed",
                    "responses_interrupted", "provider_confirmations"):
            stats.setdefault(key, 0)
        stats["provider_request_started"] = bool(stats["requests_started"])

    def start(self):
        with self.lock:
            if self.closed:
                return None
            row = self.stats
            row["requests_started"] += 1
            index = row["requests_started"]
            self.active[index] = dict(start=time.monotonic(), phase="connect", http_status=None, completed=False)
            row.update(provider_inflight=True, provider_request_started=True, last_request_at=utc_now(),
                       http_status=None)
            return index

    def phase(self, index, phase, status=None):
        with self.lock:
            if index not in self.active:
                return False
            request = self.active[index]
            request["phase"] = phase
            row = self.stats
            if status is not None:
                request["http_status"] = row["http_status"] = status
                row["routed_requests"] += 1
                if status == 200:
                    row["routed_ok"] += 1
                    row["last_ok_status"] = status
            if phase == "downstream":
                row["last_response_at"] = utc_now()
            return True

    def complete(self, index, name):
        with self.lock:
            request = self.active.get(index)
            if request and not request["completed"] and request["http_status"] == 200:
                request["completed"] = True
                self.stats["responses_completed"] += 1
                if name and name == self.provider:
                    self.stats["provider_confirmations"] += 1

    def finish(self, index, reason=None):
        with self.lock:
            request = self.active.pop(index, None)
            if request is None:
                return
            row = self.stats
            if request["http_status"] not in (None, 200):
                row["responses_failed"] += 1
            elif not request["completed"]:
                row["responses_interrupted"] += 1
                if not reason and request["http_status"] == 200:
                    reason = "incomplete_stream"
            if reason:
                row["relay_error"] = dict(source="relay", request_index=index, phase=request["phase"],
                                          http_status=request["http_status"], reason=reason)
            row["provider_inflight"] = bool(self.active)
            row["provider_seconds"] = round((row.get("provider_seconds") or 0)
                                             + time.monotonic() - request["start"], 4)

    def close(self, reason):
        with self.lock:
            self.closed = True
            pending = list(self.active)
        for index in pending:
            self.finish(index, reason)
        row = self.stats
        row["confirmation_coverage"] = dict(provider=self.provider, confirmed=row["provider_confirmations"],
                                            http_200=row["routed_ok"], completed=row["responses_completed"])


def completed_event(line):
    if not line.startswith(b"data:") or b"response.completed" not in line:
        return False
    try:
        event = json.loads(line[5:])
        return event.get("type") == "response.completed" and isinstance(event.get("response"), dict)
    except (ValueError, AttributeError, RecursionError):
        return False


def worker_reminder(stats, remaining):
    if remaining <= stats.get("reserve_s", 0):
        return f"At most {int(remaining)} seconds remain. Finish now according to the task deadline instructions."
    if stats.get("checkpoint_overdue") or stats.get("checkpoint_stale") or stats.get("checkpoint_invalid"):
        return "Update WORKER-REPORT.md and the checklist according to the task instructions before proceeding."
    return ""


class RoutedResponses(BaseHTTPRequestHandler):
    """One local CLI, one model, one fixed upstream path. No access logs or redirects."""

    def log_message(self, *args):
        pass

    def _forward_error(self, response, raw_body, overflow):
        self.send_response(response.status)
        for name in ("Content-Type", "Retry-After"):
            if value := response.getheader(name):
                self.send_header(name, value)
        if not overflow:
            self.send_header("Content-Length", str(len(raw_body)))
        self.end_headers()
        if raw_body:
            self.wfile.write(raw_body)
        if overflow:
            while chunk := response.read(MAX_ERROR_BYTES):
                if not isinstance(chunk, (bytes, bytearray)):
                    break
                self.wfile.write(chunk)

    def _trip_for_limit_error(self, guard, status, limit_source, error_reason):
        if limit_source == "openrouter_credits" and error_reason == "weight_exceeds_budget":
            guard.trip(
                "openrouter_credits",
                source="account_balance",
                limit_source="openrouter_credits",
                error_reason="weight_exceeds_budget",
                message=(
                    "A single request's estimated cost exceeds the available budget even though "
                    "the account balance may be positive (openrouter_credits / weight_exceeds_budget). "
                    "Reduce the request size (prompt or max_tokens) or add credits before resuming."
                ),
            )
            return
        if limit_source in PAUSE_LIMIT_SOURCES:
            source, label = PAUSE_LIMIT_SOURCES[limit_source]
            guard.trip(
                limit_source,
                source=source,
                limit_source=limit_source,
                error_reason=error_reason,
                message=f"{label} ({limit_source}).",
            )
            return
        guard.trip(
            "provider_payment_required",
            error_reason=error_reason,
            message=f"OpenRouter returned HTTP {status} Payment Required.",
        )

    def do_POST(self):
        server = self.server
        self.connection.settimeout(30)
        if server.mismatch or self.path != "/v1/responses" or not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(), server.authorization):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 64 * 1024 * 1024 or self.headers.get("Transfer-Encoding"):
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict) or body.get("model") != server.model or "models" in body:
                raise ValueError
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        if server.endpoint is not None:
            body["provider"] = {"only": [server.endpoint], "order": [server.endpoint], "allow_fallbacks": False}
        else:
            body.pop("provider", None)  # guarded default routing, not a CLI-selected override
        guard = server.budget_guard
        headers = {"Authorization": "Bearer " + os.environ[KEY], "Content-Type": "application/json",
                   "Accept": "text/event-stream", "X-OpenRouter-Metadata": "enabled"}
        remaining = server.deadline - time.monotonic()
        if remaining <= 0:
            self.send_error(504)
            return
        reminder = worker_reminder(server.stats, remaining)
        if reminder and isinstance(body.get("instructions", ""), str):
            body["instructions"] = body.get("instructions", "") + "\n" + reminder
        payload = json.dumps(body).encode()
        metrics = server.metrics
        in_flight_retries = 0
        while True:
            remaining = server.deadline - time.monotonic()
            if remaining <= 0:
                self.send_error(504)
                return
            index = None if guard else metrics.start()
            if guard is None and index is None:
                return
            conn = None
            started = False
            reason = None
            retry_wait_s = None
            try:
                with closing(upstream(min(remaining, 10) if guard else remaining)) as conn:
                    if guard:
                        index = guard.send(conn, payload, headers, metrics, server.deadline)
                        if conn.sock is not None:
                            conn.sock.settimeout(max(.1, server.deadline - time.monotonic()))
                    else:
                        conn.request("POST", "/api/v1/responses", payload, headers)
                    if not metrics.phase(index, "headers"):
                        return
                    response = conn.getresponse()
                    if not metrics.phase(index, "downstream", response.status):
                        return
                    if guard and response.status in (402, 403):
                        raw_body, overflow = _read_bounded_body(response)
                        limit_source, error_reason = (None, None) if overflow else parse_limit_error(raw_body)
                        if response.status == 402 and limit_source == "openrouter_in_flight_budget":
                            wait_s = _parse_retry_after(response.getheader("Retry-After"))
                            if (in_flight_retries < MAX_IN_FLIGHT_RETRIES
                                    and wait_s is not None
                                    and wait_s <= MAX_IN_FLIGHT_WAIT_S
                                    and time.monotonic() + wait_s < server.deadline):
                                reason = "openrouter_in_flight_budget"
                                retry_wait_s = wait_s
                            else:
                                server.in_flight_exhausted = True
                                reason = "openrouter_in_flight_budget"
                                self._forward_error(response, raw_body, overflow)
                                started = True
                                return
                        elif response.status == 402 or limit_source in PAUSE_LIMIT_SOURCES:
                            self._trip_for_limit_error(guard, response.status, limit_source, error_reason)
                            reason = guard.detail["reason"] if guard.detail else "provider_payment_required"
                            self._forward_error(response, raw_body, overflow)
                            started = True
                            return
                        else:
                            self._forward_error(response, raw_body, overflow)
                            started = True
                            return
                    else:
                        if 300 <= response.status < 400:
                            self.send_error(400)
                            return
                        self.send_response(response.status)
                        for name in ("Content-Type", "Retry-After"):
                            if value := response.getheader(name):
                                self.send_header(name, value)
                        self.end_headers()
                        started = True
                        while metrics.phase(index, "stream") and (line := response.readline(8 * 1024 * 1024)):
                            if completed_event(line):
                                name = selected_provider(line)
                                if name and server.provider_name and name != server.provider_name:
                                    server.mismatch = True
                                    reason = "endpoint_mismatch"
                                    return
                                metrics.complete(index, name)
                            if not metrics.phase(index, "downstream"):
                                return
                            self.wfile.write(line)
            except Failure as exc:
                if not started:
                    self.send_error(402 if exc.code == "budget_pause" else 503, "Request not forwarded")
                return
            except (OSError, http.client.HTTPException) as exc:
                reason = "timeout" if isinstance(exc, TimeoutError) else network_reason(str(exc)) or "request_failed"
                server.network_error = reason
                metrics.finish(index, reason)
                if not started:
                    try:
                        self.send_error(502)
                    except OSError:
                        pass
                return
            finally:
                if guard and conn is not None:
                    guard.forget(conn)
                if index is not None:
                    metrics.finish(index, reason)
            if retry_wait_s is None:
                return
            if guard.wait_interruptible(retry_wait_s):
                if guard.paused.is_set():
                    self.send_error(402, "Request not forwarded")
                return
            in_flight_retries += 1
            server.stats["in_flight_retries"] = server.stats.get("in_flight_retries", 0) + 1


class LoopbackHTTPServer(ThreadingHTTPServer):
    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)

    def server_bind(self):
        # HTTPServer.server_bind reverse-resolves even a numeric loopback
        # address. Local setup must not block on DNS or consume the deadline.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


@contextmanager
def route(info, env, stats, deadline, budget_guard=None):
    # Always route through the loopback relay so the CLI receives only an ephemeral token.
    with LoopbackHTTPServer(RoutedResponses) as server:
        token = secrets.token_urlsafe(32)
        env[KEY] = token
        server.authorization = ("Bearer " + token).encode()
        server.model = info["model"]
        server.endpoint = info.get("endpoint")
        server.provider_name = info.get("provider_name")
        server.budget_guard = budget_guard
        server.mismatch = False
        server.in_flight_exhausted = False
        server.deadline = deadline
        server.stats = stats
        server.network_error = None
        server.metrics = RelayMetrics(stats, server.provider_name)
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        monitor = None
        if budget_guard:
            monitor = threading.Thread(target=budget_guard.watch, daemon=True)
            monitor.start()
        reason = "cli_exited"
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", server
        except Failure as exc:
            reason = exc.code
            raise
        finally:
            if budget_guard:
                budget_guard.stop()
                monitor.join()
            server.metrics.close("budget_pause" if budget_guard and budget_guard.detail else reason)
            server.shutdown()
            thread.join()


def run(work, prompt, model, effort, stats, unchanged, timeout=DEFAULT_TIMEOUT, readonly=False, tools=(), endpoint=None,
        budget=None):
    if not os.environ.get(KEY, "").strip():
        if budget is not None:
            raise BudgetGuard(budget, stats).trip("missing_key")
        raise Failure("missing_key")
    if contains_secret(prompt):
        raise Failure("secret_in_prompt")
    end = time.monotonic() + timeout
    deadline = datetime.now(timezone.utc) + timedelta(seconds=timeout)
    reserve = min(300, max(1, timeout // 10))
    soft = deadline - timedelta(seconds=reserve)
    stats.update(timeout_s=timeout, reserve_s=reserve, deadline_at=deadline.isoformat(),
                 soft_limit_at=soft.isoformat(), cli_started=False, provider_request_started=False)
    prompt += (f"\nTime limit: {timeout} seconds. Check UTC time after each item and before any long operation. "
               f"Begin wrapping up at {soft.isoformat()} and return your result before {deadline.isoformat()}.")
    if budget is not None:
        prompt += ("\nA host budget guard may stop this attempt. If writable, keep the permitted checklist and "
                   "WORKER-REPORT.md current as work completes; never defer the checkpoint until another model request.")
    stats.setdefault("provider_seconds", None)
    info = None
    session_state = getattr(_BUDGET_SESSION, "state", None)
    if session_state is None:
        session_state = {}
    for attempt in range(3):
        guard = BudgetGuard(budget, stats, budget_state=session_state) if budget is not None else None
        try:
            if guard:
                guard.check()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise Failure("timeout")
            if info is None:
                info = catalog(model, effort, min(15, remaining), endpoint=endpoint)
                stats.update(catalog_model=info["model"], catalog_efforts=info.get("efforts"))
                if endpoint is not None:
                    if info.get("endpoint") != endpoint:
                        raise Failure("endpoint_unavailable", endpoint)
                    stats.update(endpoint=endpoint, catalog_provider=info["provider_name"],
                                 catalog_quantization=info["quantization"])
            if len(prompt.encode()) > min(65536, info.get("context") or 65536):
                raise Failure("prompt_too_large")
            stats.pop("cli_diagnostic", None)
            stats.pop("http_status", None)
            stats.pop("relay_error", None)
            with tempfile.TemporaryDirectory(prefix="worker-config-") as directory, \
                    tempfile.TemporaryDirectory(prefix="worker-tools-") as helper:
                env = isolated_env(directory, with_key=False)
                before = stats.get("routed_ok", 0)
                with route(info, env, stats, end, guard) as (base_url, relay):
                    args = arguments(work, info, effort, readonly, tools, base_url,
                                     Path(helper).resolve() if os.name == "nt" and not readonly else None)
                    stats["launches"] += 1
                    stats["phase"] = "cli"
                    result = process(args, prompt, work, env, max(0, end - time.monotonic()), stats,
                                     **({"budget_guard": guard} if guard else {}))
            if guard:
                guard.raise_if_paused()
            if relay and relay.mismatch:
                raise Failure("endpoint_mismatch", endpoint)
            try:
                if len(result) == 4:
                    durations = result[3]
                    stats.update(command_seconds=round(sum(durations), 4), timed_commands=len(durations))
                report = interpret(*result[:3], stats)
            except Failure as exc:
                if (relay and relay.in_flight_exhausted and not (guard and guard.detail is not None)):
                    detail = stats.get("relay_error") or dict(
                        source="relay", http_status=402, reason="openrouter_in_flight_budget"
                    )
                    error = Failure("openrouter_in_flight_budget", detail)
                    error.partial = getattr(exc, "partial", False) or stats["routed_ok"] > before
                    raise error from None
                if (relay and stats.get("relay_error") and (relay.network_error or
                        stats["relay_error"]["reason"] == "incomplete_stream")
                        and exc.code in ("overloaded", "network", "cli_error", "missing_result")):
                    error = Failure("network", stats["relay_error"])
                    error.partial = getattr(exc, "partial", False) or stats["routed_ok"] > before
                    raise error from None
                raise
            if relay and stats["routed_ok"] == before:
                raise Failure("endpoint_unconfirmed" if endpoint else "request_unconfirmed", endpoint)
            return report
        except Failure as exc:
            if guard and guard.detail is not None and exc.code != "cancelled":
                stats.update(getattr(exc, "metrics", {}))
                guard.raise_if_paused()
            if exc.code in ("timeout", "cancelled"):
                stats.update(getattr(exc, "metrics", {}))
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
            stats["phase"] = "retry_wait"
            time.sleep(delay)
        finally:
            if (info and info.get("provider_name") and stats.get("routed_ok")
                    and stats.get("provider_confirmations") == stats["routed_ok"]
                    and stats.get("relay_error", {}).get("reason") != "endpoint_mismatch"):
                stats["confirmed_provider"] = info["provider_name"]
            else:
                stats.pop("confirmed_provider", None)
