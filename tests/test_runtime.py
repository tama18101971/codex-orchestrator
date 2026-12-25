from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/orchestrator/scripts"))
import orchestrator as o
import planbundle
import provider as p
import workspace as ws

MODEL = "vendor/agent"
INFO = dict(model=MODEL, context=32768)
SECRET = "dummy-unit-key-123"
REPORT = dict(done=[1], status="done", summary="tested", build="passed", tests="passed")
REVIEW = dict(REPORT, done=[1, 2], summary="Both tasks verified, host pytest passed", build="skipped")


def events(report, commands=None):
    if commands is None:
        commands = [dict(command="pio run", exit_code=0), dict(command="python test.py", exit_code=0)]
    checks = [dict(type="item.completed", item=dict(type="command_execution", **command))
              for command in commands]
    return b"\n".join(json.dumps(item).encode() for item in checks + [
        dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(report))),
        dict(type="turn.completed", usage=dict(input_tokens=42, output_tokens=7, cached_input_tokens=0))])


class SandboxProbe(unittest.TestCase):
    def test_platform_probe_and_worker_permissions(self):
        def echo(args, *, cwd, env, **kwargs):
            self.assertNotIn(p.KEY, env)
            self.assertNotIn(SECRET, str(args))
            self.assertNotIn("exec", args)
            self.assertEqual(args[2:5], ["sandbox", "-P", "worker"])
            self.assertIn('windows.sandbox="mxc"', args)
            self.assertIn("permissions.worker.network.enabled=false", args)
            self.assertIn('permissions.worker.filesystem={":minimal"="read",":workspace_roots"="read"',
                          next(a for a in args if a.startswith("permissions.worker.filesystem=")))
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertEqual(kwargs["timeout"], p.PROBE_TIMEOUT)
            return subprocess.CompletedProcess(args, 0, args[-1].encode() + b"\r\n", b"")

        with patch.dict(os.environ, {p.KEY: SECRET}), patch.object(p.shutil, "which", return_value=str(Path.cwd().parent / "codex.exe")), \
                patch.object(p.subprocess, "run", side_effect=echo) as command:
            result = p.probe_mxc(readonly=True, timeout=3600)
            if os.name == "nt":
                command.assert_called_once()
                self.assertEqual(result["status"], "passed")
            else:
                command.assert_not_called()
                self.assertEqual(result["status"], "not_applicable")

    @unittest.skipUnless(os.name == "nt", "Windows executable search")
    def test_rejects_project_local_cli(self):
        with patch.object(p.shutil, "which", return_value=str(Path.cwd() / "codex.exe")), \
                self.assertRaisesRegex(p.Failure, "codex_binary_required"):
            p.probe_mxc()

    def test_errors_are_classified_and_sanitized(self):
        cases = [
            (b"app runtime provisioning service is unavailable; refusing helper fallback",
             "mxc_provisioning_unavailable"),
            (b"CreateProcessSecurityEnvironment failed HRESULT = 0x800706D9", "mxc_0x800706d9"),
            (b"windows sandbox failed: open sandbox provisioning service", "mxc_service_unavailable"),
            (b"MXC launcher: backend_error", "mxc_environment_failed"),
            (b"", "mxc_probe_failed"),
            (subprocess.TimeoutExpired("probe", 1), "mxc_probe_timeout"),
            (OSError(SECRET), "mxc_launch_failed"),
        ]
        with patch.dict(os.environ, {"SYSTEMROOT": "C:/Windows"}):
            for failure, reason in cases:
                with self.subTest(reason=reason), patch.object(p.subprocess, "run") as command:
                    if isinstance(failure, bytes):
                        command.return_value = subprocess.CompletedProcess(
                            [], int(bool(failure)), b"wrong", failure + b"\n" + SECRET.encode())
                    else:
                        command.side_effect = failure
                    with self.assertRaisesRegex(p.Failure, "sandbox") as error:
                        p.run_probe("codex", Path.cwd(), Path.cwd(), [], 1)
                    self.assertEqual(error.exception.detail["reason"], reason)
                    self.assertEqual(error.exception.detail["phase"], "preflight")
                    self.assertNotIn(SECRET, str(error.exception))
                    command.assert_called_once()


def _stub_unpinned_route(testcase):
    """Run the real loopback relay, simulating one HTTP 200 for unpinned mock workers."""
    real_route = p.route

    @contextmanager
    def wrapped(info, env, stats, deadline, budget_guard=None):
        with real_route(info, env, stats, deadline, budget_guard) as (url, relay):
            testcase.assertTrue(url and url.startswith("http://127.0.0.1:"))
            testcase.assertNotEqual(env.get(p.KEY), SECRET)
            yield url, relay
            if "endpoint" not in info and relay is not None:
                prior = stats.get("provider_seconds")
                index = relay.metrics.start()
                if index is not None:
                    relay.metrics.phase(index, "stream", 200)
                    relay.metrics.complete(index, None)
                    relay.metrics.finish(index)
                if prior is not None:
                    stats["provider_seconds"] = prior

    return patch.object(p, "route", wrapped)


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "Проект 1"
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.file = self.root / "src/main.c"
        self.file.write_bytes(b"dirty\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {
            p.KEY: SECRET, "CODEX_HOME": "wrong", "TOKEN": SECRET}))
        self.enterContext(patch.object(p, "catalog", return_value=INFO))
        self.real_which = p.shutil.which
        self.enterContext(patch.object(p.shutil, "which", return_value=str(Path.cwd().parent / "codex.exe")))
        self.usage = self.enterContext(patch.object(p, "key_usage", return_value=None))
        self.probe = self.enterContext(patch.object(p, "probe_mxc", return_value={"status": "passed"}))
        self.sleep = self.enterContext(patch.object(p.time, "sleep"))
        self.enterContext(patch.object(p, "_key_observation", return_value=(
            SimpleNamespace(limit=p.Decimal("10"), limit_remaining=p.Decimal("5"),
                            effective_budget_remaining=None), None)))
        self.enterContext(patch.object(p, "_credits_observation", return_value=(
            SimpleNamespace(total_credits=p.Decimal("100"), total_usage=p.Decimal("0"),
                            balance=p.Decimal("100")), None, True)))
        self.enterContext(_stub_unpinned_route(self))
        self.name = ""

    def call(self, action, data=None):
        return o.handle(self.root, action, self.name, data)

    def start(self, command=None, **extra):
        data = {"command": command or f"$orchestrator provider=openrouter model={MODEL} effort=high -- work",
                "scope": ["src/"], **extra}
        setup = self.call("init", data)
        self.name = setup["plan"] or setup["id"]

    def fake(self, args, prompt, work, env, timeout, stats=None, budget_guard=None):
        self.assertNotIn(SECRET, str(args) + prompt)
        self.assertNotIn("TOKEN", env)
        self.assertNotEqual(env["CODEX_HOME"], "wrong")
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn("--no-subagents", args)
        self.assertIn(MODEL, args)
        self.assertFalse((work / ".env").exists())
        self.assertFalse((work / ".codex").exists())
        (work / "src/main.c").write_bytes(b"second\n" if "part2" in prompt else b"edited\n")
        return 0, events(REPORT), SECRET.encode()

    def test_mxc_gate_precedes_network_and_attempt(self):
        self.start(stages=[dict(tasks=["task"], scope=["src/"])] * 2)
        before = self.call("status")
        plan = (self.root / self.name).read_bytes()
        detail = dict(source="mxc_probe", reason="mxc_0x800706d9", partial=False)
        self.probe.side_effect = p.Failure("sandbox", detail)
        with patch.object(p, "process") as worker, self.assertRaisesRegex(p.Failure, "sandbox"):
            self.call("run")
        worker.assert_not_called()
        self.usage.assert_not_called()
        p.catalog.assert_not_called()
        self.probe.assert_called_once_with(False, (), p.DEFAULT_TIMEOUT)
        self.assertEqual(self.call("status"), before)
        self.assertEqual((self.root / self.name).read_bytes(), plan)
        row = json.loads((self.root / ws.STATE / "stats/usage.jsonl").read_bytes())
        self.assertEqual((row["sandbox_probe"], row["launches"], row["detail"]), ("failed", 0, detail))
        self.probe.side_effect = None
        with patch.object(p, "process", side_effect=self.fake):
            self.assertEqual(self.call("run")["metrics"]["sandbox_probe"], "passed")
        self.assertEqual(self.call("status")["attempt"], 1)

    def test_probe_id_without_key_uses_stage_profile(self):
        self.start(readonly=True, scope=[])
        del os.environ[p.KEY]
        before = self.call("status")
        tools = [self.root / "src"]
        o.handle(self.root, "probe", self.name, timeout=7, tools=tools)
        self.probe.assert_called_once_with(True, tools, 7)
        self.assertEqual(self.call("status"), before)
        self.usage.assert_not_called()
        p.catalog.assert_not_called()

    def test_mxc_failure_after_probe_is_not_retried(self):
        self.start()
        message = b"CreateProcessSecurityEnvironment failed (HRESULT = 0x800706D9) " + SECRET.encode()
        with patch.object(p, "process", return_value=(1, b"", message)) as proc, \
                self.assertRaisesRegex(p.Failure, "sandbox"):
            self.call("run")
        proc.assert_called_once()
        before = self.call("status")
        self.assertEqual(before["interruption_detail"]["reason"], "mxc_0x800706d9")
        self.assertNotIn(SECRET, str(before))
        self.probe.side_effect = p.Failure("sandbox", {"source": "mxc_probe"})
        with self.assertRaisesRegex(p.Failure, "sandbox"):
            self.call("run")
        self.assertEqual(self.call("status"), before)

    def test_command_mxc_diagnostic(self):
        row = {}
        p.interpret(0, events(REPORT, [dict(command="pytest", exit_code=1,
                    aggregated_output="MXC launcher: HRESULT = 0x800706D9 " + SECRET)]), b"", row)
        self.assertEqual(row["tool_error"], "mxc_0x800706d9")
        self.assertEqual(row["check_results"][0]["reason"], "mxc_0x800706d9")
        self.assertFalse(row["test_evidence"])
        self.assertNotIn(SECRET, str(row))

    def test_live_status_and_final_progress(self):
        self.start(stages=[dict(tasks=["part1"], scope=["src/"])] * 2)
        folder = self.root / ws.STATE / "runs" / Path(self.name).stem / "1"

        def active(args, prompt, work, env, timeout, stats, budget_guard=None):
            self.assertEqual(self.call("status")["status"], "running")
            with self.assertRaisesRegex(p.Failure, "project_busy"):
                self.call("run")
            stats.update(routed_requests=8, routed_ok=7, provider_confirmations=6,
                         provider_seconds=1.5, provider_inflight=True)
            self.assertEqual(o.live_metrics(stats)["phase"], "provider")
            (work / o.NOTES).write_text("first draft", encoding="utf-8")
            return self.fake(args, prompt, work, env, timeout)

        with patch.object(p, "process", side_effect=active):
            self.call("run")
        data = json.loads((folder / "progress.json").read_bytes())
        self.assertEqual((data["status"], data["phase"]), ("review", "finished"))
        self.assertEqual(data["provider_confirmations"], 6)
        self.assertEqual(data["changed_files"], 1)
        self.assertEqual(data["provider_seconds"], 1.5)
        self.assertTrue(data["summary_updated_at"])
        self.assertNotIn("first draft", str(data))

    def test_final_command_time_from_cli_result(self):
        for durations in ([], [0.2, 0.3]):
            self.start()
            def worker(*args, budget_guard=None):
                return (*self.fake(*args), durations)
            with patch.object(p, "process", side_effect=worker):
                metrics = self.call("run")["metrics"]
            self.assertEqual(metrics["command_seconds"], sum(durations))
            self.assertEqual(metrics["timed_commands"], len(durations))

    def test_dead_controller_status(self):
        self.start()
        path = self.root / ws.STATE / "runs" / self.name / "state.json"
        state = json.loads(path.read_bytes())
        state.update(status="running", controller_pid=123)
        ws.save(path, state)
        with patch.object(o, "process_alive", return_value=False):
            status = self.call("status")
            self.assertEqual(status["status"], "interrupted")
            self.assertEqual(status["interruption"], "controller_exited")
        self.assertEqual(json.loads(path.read_bytes()), state)

    def test_report_clock_tracks_content(self):
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name
        state = json.loads((folder / "state.json").read_bytes())
        (self.root / o.PROGRESS).write_text(o.checklist(state), encoding="utf-8")
        notes = self.root / o.NOTES
        with patch.object(p, "utc_now", side_effect=["one", "two"]):
            for text, expected in [("", None), ("hello", "one"), ("hello", "one"), ("new", "two")]:
                notes.write_text(text, encoding="utf-8")
                o.checkpoint(self.root, folder, state, {}, {}, {})
                self.assertEqual(state["interim_report"]["summary_updated_at"], expected)

    def test_live_command_activity(self):
        item = dict(type="command_execution", id=SECRET)
        stats = {}
        def stream():
            for kind in ("started", "completed"):
                yield json.dumps(dict(type="item." + kind, item=item)).encode()
                self.assertTrue(stats["last_cli_event_at"])
                if kind == "started":
                    self.assertEqual(o.live_metrics(stats)["phase"], "command")
        from contextlib import closing
        p.collect_events(closing(stream()), [], [], stats)
        self.assertEqual(stats["timed_commands"], 1)
        self.assertNotIn(SECRET, str(stats))

    def test_structured_fix_and_inherited_summary(self):
        self.start()
        def first(args, prompt, work, *rest, budget_guard=None):
            (work / o.NOTES).write_text("prior", encoding="utf-8")
            return self.fake(args, prompt, work, *rest)
        with patch.object(p, "process", side_effect=first):
            self.call("run")
        issue = dict(id="G.target", command="pytest -q", exit_code=1, path="src/main.c",
                     line=7, summary="Missing import")
        with self.assertRaisesRegex(p.Failure, "invalid_findings"):
            self.call("fix", dict(feedback="fix", findings=[dict(issue, line=False)]))
        self.call("fix", dict(feedback="fix", findings=[issue, dict(summary="Format")]))
        self.assertEqual(self.call("status")["fix_done"], [])
        def correction(args, prompt, work, *rest, budget_guard=None):
            path = work / o.PROGRESS
            text = path.read_text(encoding="utf-8")
            self.assertIn("[x] T1.", text)
            self.assertIn("[ ] F1.", text)
            self.assertIn("[ ] F2.", text)
            self.assertIn('"line": 7', prompt)
            path.write_text(text.replace("[ ] F1", "[x] F1"), encoding="utf-8")
            raise p.Failure("timeout")
        with patch.object(p, "process", side_effect=correction), self.assertRaisesRegex(p.Failure, "timeout"):
            self.call("run")
        status = self.call("status")
        self.assertEqual(status["fix_done"], [1])
        self.assertEqual(status["interim_report"]["summary_attempt"], 1)
        self.assertEqual(status["interim_report"]["attempt"], 2)
        self.assertEqual(status["interim_report"]["fix_total"], 2)
        self.call("fix", dict(feedback="remaining"))
        self.assertEqual(self.call("status")["fix_done"], [])

    def test_failure_counts_and_powershell_argv(self):
        command = "pwsh -NoProfile -Command 'python' '-m' 'pytest' '-q'"
        self.assertEqual(p.verification_commands(command), ([("test", "pytest")], None))
        for suffix in (" ';' 'echo'", " '$unknown'", " 'broken"):
            self.assertEqual(p.verification_commands(command + suffix)[1], "ambiguous_shell_arguments")
        stream = events(REPORT, [dict(command=command, exit_code=5),
                                 dict(command="unknown", exit_code=1, aggregated_output="ModuleNotFoundError " + SECRET),
                                 dict(command="unknown", exit_code=1, aggregated_output="ImportError"),
                                 dict(command=command, exit_code=0)])
        row = {}
        p.interpret(0, stream, b"", row)
        self.assertEqual(row["command_failures"], dict(no_tests_collected=1, missing_dependency=2))
        self.assertEqual(p.interrupted_checks(stream)["command_failures"], row["command_failures"])
        self.assertNotIn(SECRET, str(row))

    def test_pytest_plugin_autoload(self):
        from types import SimpleNamespace
        with patch("importlib.metadata.entry_points", return_value=[SimpleNamespace(value="pytestqt.plugin")]):
            os.environ.pop("PYTEST_ADDOPTS", None)
            os.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
            self.assertEqual(self.call("pytest-plugins")["plugin_args"], [])
            os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            self.assertEqual(self.call("pytest-plugins")["plugin_args"], ["-p", "pytestqt.plugin"])
            os.environ["PYTEST_ADDOPTS"] = "-p pytestqt.plugin"
            self.assertEqual(self.call("pytest-plugins")["plugin_args"], [])

    def test_interim_checkpoint_and_recovery(self):
        self.start()

        def timeout(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.fake(args, prompt, work, env, timeout)
            self.assertIn(o.NOTES, prompt)
            (work / o.NOTES).write_text("Остался pytest", encoding="utf-8")
            progress = work / o.PROGRESS
            progress.write_bytes(progress.read_bytes().replace(b"[ ]", b"[x]"))
            raise p.Failure("timeout")

        with patch.object(p, "process", side_effect=timeout), self.assertRaisesRegex(p.Failure, "timeout"):
            self.call("run")
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        interim = json.loads((folder / "interim-1.json").read_bytes())
        self.assertEqual(self.call("status")["interim_report"], interim)
        self.assertEqual(interim["done"], [1])
        self.assertEqual(interim["changed_paths"], ["src/main.c"])
        self.assertEqual(interim["summary"], "Остался pytest")
        self.assertFalse((folder / "work" / o.NOTES).exists())
        self.assertEqual(self.call("review")["report"]["status"], "interrupted")
        self.call("fix", dict(feedback="finish"))

        def finish(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.assertEqual((work / o.NOTES).read_text(encoding="utf-8"), interim["summary"])
            (work / o.NOTES).write_text(SECRET)
            return self.fake(args, prompt, work, env, timeout)

        with patch.object(p, "process", side_effect=finish):
            self.call("run")
        for path in folder.glob("interim-*.json"):
            self.assertNotIn(SECRET.encode(), path.read_bytes())

    def test_checkpoint_health_and_partial_result(self):
        self.assertEqual(p.worker_reminder({"reserve_s": 30}, 31), "")
        self.assertIn("20", p.worker_reminder({"reserve_s": 30, "checkpoint_stale": True}, 20.5))
        self.assertIn(o.NOTES, p.worker_reminder({"checkpoint_overdue": True}, 200))
        state = dict(readonly=False, attempt=2, start=0)
        with patch.object(o.time, "time", return_value=600):
            old = "1970-01-01T00:01:00+00:00"
            self.assertTrue(o.report_health(state, {}, 1, old)["checkpoint_overdue"])
            self.assertTrue(o.report_health(state, {}, 2, old)["checkpoint_stale"])
            self.assertEqual(o.report_health(state, {}, 2, old)["summary_age_s"], 540)
            self.assertFalse(o.report_health(state, {}, 2, old)["checkpoint_missing"])
        self.start()
        def partial(args, prompt, work, env, timeout, stats, budget_guard=None):
            self.assertIn(stats["soft_limit_at"], prompt)
            self.assertIn(stats["deadline_at"], prompt)
            self.assertEqual(stats["reserve_s"], 300)
            self.fake(args, prompt, work, env, timeout)
            (work / o.NOTES).write_bytes(SECRET.encode())
            checks = work / o.PROGRESS
            checks.write_bytes(checks.read_bytes().replace(b"[ ]", b"[x]"))
            return 0, events(dict(REPORT, status="partial", summary="time limit")), b""
        with patch.object(p, "process", side_effect=partial):
            self.assertIn("partial_work", self.call("run")["report"]["issues"])
        status = self.call("status")
        self.assertEqual(status["status"], "blocked")
        self.assertEqual(status["executor_report"]["status"], "partial")
        self.assertTrue(status["progress"]["checkpoint_missing"])
        self.assertTrue(status["progress"]["checkpoint_invalid"])
        self.assertEqual(status["interim_report"]["done"], [1])
        self.assertEqual(status["interim_report"]["activity"]["commands"], 2)
        self.assertNotIn(SECRET, str(status))
        with self.assertRaisesRegex(p.Failure, "review_required"):
            self.call("accept")
        self.call("fix", dict(feedback="finish"))

    def test_loop_and_ambiguous_shape_do_not_log_arguments(self):
        cmd = "pwsh -Command 'python' '-m' 'pytest' '$" + SECRET + "'"
        stream = events(REPORT, [dict(command=cmd, exit_code=1)] * 5)
        row = {}
        p.interpret(0, stream, b"", row)
        for metrics in (row, p.interrupted_checks(stream)):
            self.assertEqual(metrics["repeated_commands"], 4)
            self.assertTrue(metrics["possible_command_loop"])
            self.assertEqual(metrics["shell_shapes"][0], dict(command_index=1, argc=4, powershell=True,
                                                             expansion=True, operator=False, quoting_error=False))
            self.assertNotIn(SECRET, str(metrics))

    def test_preplanned_split_suite_and_receipt(self):
        checks = {"G.full": "tests"}
        commands = {"G.full": "pytest -q"}
        with self.assertRaisesRegex(p.Failure, "invalid_host_commands"):
            self.start(required_checks=checks, host_commands={})
        self.start(stages=[dict(tasks=["task"], scope=["src/"], environments={"G": "C:/gui/python.exe"},
                                required_checks=checks)] * 2)
        self.call("plan-checks", commands)
        self.assertEqual(self.call("status")["check_plan"]["G.full"]["command"], "pytest -q")
        with self.assertRaisesRegex(p.Failure, "already_planned"):
            self.call("plan-checks", commands)
        folder = self.root / ws.STATE / "runs" / Path(self.name).stem / "1"
        def worker(*args, budget_guard=None):
            pre = json.loads((folder / "preflight-1.json").read_bytes())
            self.assertEqual(pre["check_plan"]["G.full"], dict(command="pytest -q", reason="host_only", kind="tests"))
            self.assertEqual(pre["done"], [])
            return self.fake(*args)
        with patch.object(p, "process", side_effect=worker):
            digest = self.call("run")["changes"]["digest"]
        common = dict(digest=digest, id="G.full")
        start = dict(common, event="start", command="pytest -q", unsandboxed=True)
        end = dict(common, event="finish", exit_code=0, summary="split")
        with self.assertRaisesRegex(p.Failure, "host_command_mismatch"):
            self.call("host-check", dict(start, command="pytest -k small"))
        self.call("host-check", start)
        self.call("host-check", dict(end, exit_code=-1073741819, summary="Qt crash"))
        parts = [dict(command="pytest core", passed=970, failed=0, skipped=1, deselected=5, exit_code=0),
                 dict(command="pytest gui", passed=315, failed=0, skipped=0, deselected=0, exit_code=0)]
        self.call("host-check", dict(start, retry_reason="Qt isolation",
                                     part_commands=[part["command"] for part in parts]))
        for fields, error in [
                (dict(collected=1292, parts=parts), "collection_mismatch"),
                (dict(collected=1291, parts=parts[::-1]), "host_command_mismatch"),
                (dict(collected=1291, parts=[parts[0], parts[0]]), "invalid_collection"),
                (dict(collected=1291, parts=[parts[0], dict(parts[1], exit_code=1)]), "local_check_failed"),
                (dict(collected=1291, parts=[parts[0], dict(parts[1], failed=1)]), "local_check_failed")]:
            with self.assertRaisesRegex(p.Failure, error):
                self.call("host-check", dict(end, **fields))
        summary = self.call("host-check", dict(end, collected=1291, parts=parts))["results"]["G.full"]
        self.assertTrue(summary["flaky"] and summary["native_crash"])
        self.assertEqual((summary["passed"], summary["skipped"], summary["deselected"]), (1285, 1, 5))
        verify = dict(digest=digest, reason="G", checks=["recorded"], report=dict(REPORT, build="skipped"))
        report = self.call("verify", verify)["report"]
        path = self.root / report["verify_report"]
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["report"], report)
        self.assertEqual(report["local_verification"]["checks"][0]["parts"], parts)
        ws.save(path, {})
        with self.assertRaisesRegex(p.Failure, "verification_changed"):
            self.call("accept")
        ws.save(path, saved)
        receipt = self.call("accept")
        self.assertEqual(receipt["transferred_paths"], ["src/main.c"])
        self.assertEqual(receipt["verify_report"], report["verify_report"])

    def test_host_history_and_warning_comparison(self):
        self.start(stages=[dict(tasks=["task"], scope=["src/"], required_checks={"G.full": "tests"})] * 2)
        for stage in (1, 2):
            def worker(*args, budget_guard=None):
                args[2].joinpath("src/main.c").write_text(str(stage))
                return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""
            with patch.object(p, "process", side_effect=worker):
                result = self.call("run")
            self.assertEqual(result["status"], "awaiting_verify")
            status = self.call("status")
            self.assertEqual((status["attempt"], status["stage_attempt"]), (stage, 1))
            digest = result["changes"]["digest"]
            start = dict(event="start", digest=digest, id="G.full", command="pytest", unsandboxed=True)
            end = dict(event="finish", digest=digest, id="G.full", summary="passed", exit_code=0,
                       warnings=stage, warning_categories={"Qt": stage})
            verify = dict(digest=digest, checks=["recorded"], reason="host", report=dict(REPORT, build="skipped"))
            with self.assertRaisesRegex(p.Failure, "review_changed"):
                self.call("host-check", dict(start, digest="stale"))
            self.call("host-check", start)
            self.assertEqual(self.call("status")["host_progress"]["current"]["command"], "pytest")
            with self.assertRaisesRegex(p.Failure, "host_check_active"):
                self.call("verify", verify)
            if stage == 1:
                self.call("host-check", dict(end, exit_code=-1073741819, summary="access violation"))
                with self.assertRaisesRegex(p.Failure, "local_check_failed"):
                    self.call("verify", verify)
                with self.assertRaisesRegex(p.Failure, "retry_reason_required"):
                    self.call("host-check", start)
                self.call("host-check", dict(start, retry_reason="fresh process"))
            progress = self.call("host-check", end)
            self.assertEqual(progress["remaining"], [])
            self.assertEqual(progress["completed"], ["G.full"])
            self.assertIn("G.full", self.call("status")["pending_verify"])
            report = self.call("verify", verify)["report"]["local_verification"]
            entry = report["host_results"]["G.full"]
            self.assertTrue(entry["requires_attention"])
            if stage == 1:
                self.assertTrue(entry["native_crash"] and entry["flaky"])
                self.assertEqual(entry["retries"], 1)
                self.assertEqual(report["runs"]["G.full"][1]["retry_reason"], "fresh process")
            else:
                self.assertEqual(entry["warning_delta"], 1)
            self.call("accept")

    def test_host_finish_keeps_failed_outcome_with_missing_collection(self):
        self.start(required_checks={"K.target": "tests"})
        with patch.object(p, "process", side_effect=self.fake):
            digest = self.call("run")["changes"]["digest"]
        common = dict(digest=digest, id="K.target")
        start = dict(common, event="start", command="pytest", unsandboxed=True)
        failed = dict(common, event="finish", exit_code=1, summary="60 passed, 3 failed, 4 errors",
                      passed=60, failed=3, errors=4, deselected=2)
        self.call("host-check", start)
        progress = self.call("host-check", failed)
        self.assertIsNone(progress["current"])
        self.assertEqual(progress["results"]["K.target"]["errors"], 4)
        self.assertEqual(progress["runs"]["K.target"][0]["deselected"], 2)

        self.call("host-check", dict(start, retry_reason="confirm original outcome"))
        progress = self.call("host-check", dict(failed, collected=None))
        self.assertIsNone(progress["current"])
        last = progress["runs"]["K.target"][-1]
        self.assertEqual(last["collection_error"], dict(code="invalid_collection", detail="collected_required"))
        self.assertEqual(last["exit_code"], 1)
        self.assertEqual(last["summary"], failed["summary"])
        self.assertEqual(last["reported_counts"], dict(passed=60, failed=3, errors=4, deselected=2))
        self.assertEqual(self.call("status")["host_progress"]["runs"]["K.target"][-1], last)
        verify = dict(digest=digest, reason="K", checks=["recorded"], report=dict(REPORT, build="skipped"))
        with self.assertRaisesRegex(p.Failure, "local_check_failed"):
            self.call("verify", verify)
        self.call("fix", dict(feedback="address failed tests"))

    def test_host_finish_can_correct_collection_without_another_start(self):
        self.start(required_checks={"K.target": "tests"})
        with patch.object(p, "process", side_effect=self.fake):
            digest = self.call("run")["changes"]["digest"]
        common = dict(digest=digest, id="K.target")
        start = dict(common, event="start", command="pytest", unsandboxed=True)
        end = dict(common, event="finish", exit_code=0, summary="10 passed", passed=10, deselected=2)
        self.call("host-check", start)
        with self.assertRaisesRegex(p.Failure, "invalid_collection"):
            self.call("host-check", dict(end, collected=None))
        status = self.call("status")
        current = status["host_progress"]["current"]
        self.assertEqual(current["unvalidated_finish"]["reported_counts"], dict(passed=10, deselected=2))
        self.assertEqual(current["unvalidated_finish"]["exit_code"], 0)
        self.assertIn("K.target", status["pending_verify"])
        verify = dict(digest=digest, reason="K", checks=["recorded"], report=dict(REPORT, build="skipped"))
        with self.assertRaisesRegex(p.Failure, "host_check_active"):
            self.call("verify", verify)
        with self.assertRaisesRegex(p.Failure, "invalid_collection"):
            self.call("host-check", end)
        with self.assertRaisesRegex(p.Failure, "host_result_mismatch"):
            self.call("host-check", dict(end, exit_code=1, collected=12, skipped=0, failed=0))
        result = self.call("host-check", dict(end, collected=12, skipped=0, failed=0))
        last = result["runs"]["K.target"][0]
        self.assertEqual(last["started_at"], current["started_at"])
        self.assertEqual(last["collected"], 12)
        self.assertEqual(result["completed"], ["K.target"])
        verify_check = self.call("verify", verify)["report"]["local_verification"]["checks"][0]
        self.assertEqual(verify_check["collected"], 12)
        self.assertEqual(verify_check["deselected"], 2)

    def test_host_failures_survive_fix(self):
        self.start(required_checks={"K": "tests"})
        with patch.object(p, "process", side_effect=self.fake):
            digest = self.call("run")["changes"]["digest"]
        self.call("host-check", dict(event="start", id="K", digest=digest, command="pytest", unsandboxed=True))
        with self.assertRaisesRegex(p.Failure, "invalid_local_checks"):
            self.call("host-check", dict(event="finish", id="K", digest=digest, exit_code=0,
                                         summary="invalid", native_crash=True))
        self.call("host-check", dict(event="finish", id="K", digest=digest, exit_code=1, summary="failed"))
        self.call("fix", dict(feedback="repair"))
        state = json.loads((self.root / ws.STATE / "runs" / self.name / "state.json").read_bytes())
        self.assertEqual(state["past_host_logs"][0]["runs"]["K"][0]["exit_code"], 1)
        self.assertNotIn("host_log", state)
        with patch.object(p, "process", side_effect=self.fake):
            current = self.call("run")["changes"]["digest"]
        report = self.call("verify", dict(digest=current, reason="K rerun", report=dict(REPORT, build="skipped"),
            checks=[dict(id="K", kind="tests", command="pytest", exit_code=0, summary="passed", unsandboxed=True)]))["report"]
        saved = json.loads((self.root / report["verify_report"]).read_bytes())
        self.assertEqual(saved["previous_runs"], state["past_host_logs"])
        self.call("accept")

    def test_refresh_base_cli_preserves_patch_and_retires_old_checks(self):
        dependency = self.root / "shared.py"
        dependency.write_bytes(b"old dependency\n")
        removed = self.root / "obsolete.py"
        removed.write_bytes(b"old file\n")
        added = self.root / "extra.py"
        stage = dict(scope=["src/"], read_scope=["shared.py", "obsolete.py", "extra.py"],
                     tasks=["task"], required_checks={"G.full": "tests"})
        self.start(stages=[stage, stage], command=f"$orchestrator provider=openrouter model={MODEL} effort=high iterations=0 -- work")
        with patch.object(p, "process", side_effect=self.fake):
            old = self.call("run")["changes"]
        common = dict(id="G.full", digest=old["digest"])
        start = dict(common, event="start", command="pytest", unsandboxed=True)
        end = dict(common, event="finish", exit_code=0, summary="75 passed")
        self.call("host-check", start)
        self.call("host-check", end)
        diff = self.call("diff")
        plan = (self.root / self.name).read_bytes()
        usage = self.root / ws.STATE / "stats/usage.jsonl"
        journal = usage.read_bytes()
        dependency.write_bytes(b"new dependency\n")
        removed.unlink()
        added.write_bytes(b"new file\n")
        self.root.joinpath("outside_read_scope").write_bytes(b"independent unshared change\n")
        paths = ["extra.py", "obsolete.py", "shared.py"]
        inp = dict(digest=old["digest"], paths=paths, reason="separate dependency update")
        # Exercise argv and stdin with no provider key.
        completed = subprocess.run([sys.executable, "-I", "-B", o.__file__, "refresh-base", self.name],
                                   cwd=self.root, env=ws.git_env(), input=json.dumps(inp).encode(),
                                   capture_output=True, check=True)
        refreshed = json.loads(completed.stdout)
        new = refreshed["changes"]["digest"]
        self.assertNotEqual(new, old["digest"])
        self.assertEqual(refreshed["changes"], dict(old, digest=new))
        self.assertEqual(refreshed["status"], "awaiting_verify")
        self.assertEqual(refreshed["pending_verify"], {"G.full": "tests"})
        self.assertEqual(refreshed["base_refresh"]["paths"], paths)
        self.assertEqual(self.call("diff"), diff)
        self.assertEqual((self.root / self.name).read_bytes(), plan)
        self.assertEqual(usage.read_bytes(), journal)
        status = self.call("status")
        self.assertEqual((status["attempt"], status["stage_attempt"], status["corrections"]), (1, 1, 0))
        self.assertEqual(status["host_progress"]["runs"], {})
        self.assertEqual(status["base_refreshes"], [refreshed["base_refresh"]])
        folder = self.root / ws.STATE / "runs" / Path(self.name).stem / "1"
        for side in ("base", "work"):
            self.assertEqual((folder / side / "shared.py").read_bytes(), dependency.read_bytes())
            self.assertFalse((folder / side / "obsolete.py").exists())
            self.assertEqual((folder / side / "extra.py").read_bytes(), added.read_bytes())
        with self.assertRaisesRegex(p.Failure, "verify_required"):
            self.call("accept")
        verify = dict(digest=old["digest"], reason="host", checks=["recorded"], report=dict(REPORT, build="skipped"))
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("verify", verify)
        with self.assertRaisesRegex(p.Failure, "missing_required_checks"):
            self.call("verify", dict(verify, digest=new))
        self.call("host-check", dict(start, digest=new))
        self.call("host-check", dict(end, digest=new))
        verified = self.call("verify", dict(verify, digest=new))
        report = json.loads((self.root / verified["report"]["verify_report"]).read_bytes())
        self.assertEqual(report["base_refreshes"], [refreshed["base_refresh"]])
        self.assertEqual(report["previous_runs"][0]["digest"], old["digest"])
        self.assertEqual(report["previous_runs"][0]["runs"]["G.full"][0]["summary"], "75 passed")
        self.assertEqual(self.call("accept")["transferred_paths"], ["src/main.c"])
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        self.assertEqual(dependency.read_bytes(), b"new dependency\n")

    def test_refresh_base_refuses_stale_and_conflicting_updates(self):
        dependency = self.root / "shared.py"
        dependency.write_bytes(b"old\n")
        self.start(required_checks={"K": "tests"})
        with patch.object(p, "process", side_effect=self.fake):
            old = self.call("run")["changes"]
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        dependency.write_bytes(b"new\n")
        self.file.write_bytes(b"host edit\n")
        refresh = dict(digest=old["digest"], paths=["shared.py"], reason="external correction")
        before = self.call("status")
        for data, error in [
                (dict(refresh, digest="stale"), "review_changed"),
                (dict(refresh, paths=["../shared.py"]), "unsafe_path"),
                (dict(refresh, paths=["shared.py", "src/main.c"]), "base_refresh_overlap"),
                (refresh, "base_refresh_paths_mismatch")]:
            with self.assertRaisesRegex(p.Failure, error):
                self.call("refresh-base", data)
            self.assertEqual(self.call("status"), before)
            self.assertEqual((folder / "base/shared.py").read_bytes(), b"old\n")
        self.file.write_bytes(b"dirty\n")
        self.call("host-check", dict(event="start", digest=old["digest"], id="K", command="pytest", unsandboxed=True))
        with self.assertRaisesRegex(p.Failure, "host_check_active"):
            self.call("refresh-base", refresh)
        self.call("host-check", dict(event="finish", digest=old["digest"], id="K", exit_code=1, summary="failed"))
        (folder / "work/src/main.c").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("refresh-base", refresh)

    def test_refresh_base_restores_snapshots_if_state_cannot_be_saved(self):
        dependency = self.root / "shared.py"
        dependency.write_bytes(b"old\n")
        self.start(required_checks={"K": "tests"})
        with patch.object(p, "process", side_effect=self.fake):
            old = self.call("run")["changes"]
        dependency.write_bytes(b"new\n")
        (self.root / "added").mkdir()
        (self.root / "added/dependency.py").write_bytes(b"added\n")
        refresh = dict(digest=old["digest"], paths=["added/dependency.py", "shared.py"], reason="separate change")
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        before = self.call("status")
        with patch.object(ws, "save", side_effect=OSError("test save failure")), self.assertRaises(OSError):
            self.call("refresh-base", refresh)
        for side in ("base", "work"):
            self.assertEqual((folder / side / "shared.py").read_bytes(), b"old\n")
            self.assertFalse((folder / side / "added").exists())
        self.assertFalse(list(folder.glob("refresh-base-*")))
        self.assertEqual(ws.changes(folder, ["src/"]), old)
        self.assertEqual(self.call("status"), before)
        refreshed = self.call("refresh-base", refresh)
        self.assertNotEqual(refreshed["changes"]["digest"], old["digest"])

    def test_required_host_checks(self):
        checks = {"G.focus": "tests", "K.lint": "other"}
        self.start(required_checks=checks, environments={"G": "C:/gui/python.exe", "K": "C:/core/python.exe"})
        self.assertEqual(self.call("status")["pending_verify"], checks)

        def finish(*args, budget_guard=None):
            self.assertIn("host_only", args[1])
            self.fake(*args)
            return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""

        with patch.object(p, "process", side_effect=finish):
            initial = self.call("run")
        self.assertEqual(initial["status"], "awaiting_verify")
        with self.assertRaisesRegex(p.Failure, "verify_required"):
            self.call("accept")
        payload = dict(digest=initial["changes"]["digest"], reason="host", report=dict(REPORT, build="skipped"),
                       checks=[dict(id="G.focus", kind="tests", command="pytest", exit_code=0, summary="1 passed", unsandboxed=True)])
        with self.assertRaisesRegex(p.Failure, "missing_required_checks"):
            self.call("verify", payload)
        payload["checks"].append(dict(id="K.lint", kind="other", command="ruff check", exit_code=0, summary="ok", unsandboxed=True))
        self.assertEqual(self.call("verify", payload)["pending_verify"], {})
        self.assertEqual(self.call("status")["pending_verify"], {})
        self.assertEqual(self.call("accept")["status"], "complete")
        self.assertEqual(self.call("status")["pending_verify"], {})

    def test_legacy_host_interpreters_and_grants(self):
        stage = dict(tasks=["K C:/foo/.venv/Scripts/python.exe, G C:/gui/Scripts/python.exe."])
        self.assertEqual(o.preflight(stage, ()), {"K": "host_only", "G": "host_only"})
        path = Path(sys.executable).resolve()
        stage = dict(tasks=["task"], environments={"K": str(path), "G": str(path.parent / "absent.exe")})
        self.assertEqual(o.preflight(stage, [path.parent]), {"K": "provided", "G": "unavailable"})

    def test_cli_error_safe_detail(self):
        self.start()
        error = ("HTTP 418 invalid JSON " + SECRET + " private").encode()
        with patch.object(p, "process", return_value=(1, b"", error)), self.assertRaisesRegex(p.Failure, "cli_error"):
            self.call("run")
        detail = self.call("status")["interruption_detail"]
        self.assertEqual(detail["http_status"], 418)
        self.assertEqual(detail["category"], "cli_error")
        self.assertIn("invalid_response", detail["message"])
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertEqual(json.loads(journal)["cli_diagnostic"], detail)
        self.assertNotIn(SECRET.encode(), journal)
        self.assertNotIn(b"private", journal)

    def test_process_measures_completed_commands(self):
        item = dict(type="command_execution", id="cmd1")
        lines = [json.dumps(dict(type="item." + kind, item=item)) for kind in ("started", "completed")]
        script = f"import time;print({lines[0]!r},flush=True);time.sleep(.12);print({lines[1]!r})"
        code, stdout, _, durations = p.process([sys.executable, "-c", script], "", self.root,
                                               p.isolated_env(self.root), 5)
        self.assertEqual(code, 0)
        self.assertEqual(stdout.decode().splitlines(), lines)
        self.assertEqual(len(durations), 1)
        self.assertGreater(durations[0], 0)

    def test_msys_direct_shell_handoff(self):
        stats = dict(commands=0, successful_commands=0)
        p.evidence(dict(type="command_execution", command="bash -n install.sh", exit_code=1,
                        aggregated_output="NtCreateDirectoryObject 0xC0000022"), stats, {})
        self.assertEqual(stats["msys_checks"], {"msys.bash.1": "other"})

    def test_native_legacy_roundtrip(self):
        self.start("$orchestrator SOL -- x=y\n  task", resolved_model="native-id")
        assignment = self.call("run")
        self.probe.assert_not_called()
        self.assertIn("x=y\n      task", assignment["message"])
        self.assertEqual((assignment["model"], assignment["effort"]), ("native-id", "high"))
        self.call("report", {"report": REPORT})
        self.assertEqual(self.call("accept")["status"], "complete")
        self.assertEqual(o.parse("$orchestrator provider=openai sol work")["provider"], "openai")
        for bad in ("sol model=a work", "sol iterations=-1 work", "provider=other a task", "a effort= work"):
            with self.assertRaises(p.Failure):
                o.parse("$orchestrator " + bad)

    def test_endpoint_syntax_and_provider(self):
        prefix = f"$orchestrator provider=openrouter model={MODEL}"
        self.assertEqual(o.parse(prefix + " endpoint=crusoe/fp4 -- work")["endpoint"], "crusoe/fp4")
        for bad in ("", "https://example.org", "foo/", "a//b", "a,b", "../b", "a?b", "a endpoint=b"):
            with self.assertRaises(p.Failure):
                o.parse(prefix + f" endpoint={bad} -- work")
        with self.assertRaisesRegex(p.Failure, "endpoint_requires_openrouter"):
            o.parse("$orchestrator sol endpoint=crusoe/fp4 work")
        resume = "$orchestrator plan=plan.md endpoint=stepfun/fp8"
        self.assertEqual(o.parse(resume + " iterations=4"),
                         dict(plan="plan.md", endpoint="stepfun/fp8", iterations=4))
        for bad in (" model=other", " provider=openrouter", " effort=low", " -- work"):
            with self.assertRaisesRegex(p.Failure, "resume_only"):
                o.parse(resume + bad)
        for bad in ("", "a//b", "https://example.org", "a endpoint=b"):
            with self.assertRaises(p.Failure):
                o.parse("$orchestrator plan=plan.md endpoint=" + bad)

    def test_resume_pins_legacy_plan_and_switches_after_fix(self):
        self.start(stages=[dict(tasks=["part1"], scope=["src/"]), dict(tasks=["part2"], scope=["src/"])])
        with patch.object(p, "process", side_effect=self.fake):
            self.call("run")
            self.call("accept")
            self.call("run")
            self.call("fix", {"feedback": "retry"})
        plan = self.root / self.name
        run = self.root / ws.STATE / "runs" / plan.stem
        before = json.loads((run / "state.json").read_bytes())
        self.assertNotIn("endpoint", before)
        snapshot = (run / "2/work/src/main.c").read_bytes()
        journal = self.root / ws.STATE / "stats/usage.jsonl"
        previous = journal.read_bytes()
        p.catalog.reset_mock()
        with patch.object(p, "process") as worker:
            p.catalog.return_value = dict(INFO, endpoint="stepfun/fp8")
            self.call("resume", {"endpoint": "stepfun/fp8", "iterations": 4})
            p.catalog.assert_called_once_with(MODEL, "high", endpoint="stepfun/fp8")
            self.assertIn("endpoint=stepfun/fp8, iterations=4", plan.read_text(encoding="utf-8"))
            p.catalog.return_value = dict(INFO, endpoint="crusoe/fp4")
            result = o.handle(self.root, "resume", plan.stem, {"endpoint": "crusoe/fp4"})
            self.assertEqual(result, self.call("status"))
            self.assertEqual((result["stage"], result["corrections"], result["iterations"]), (1, 1, 4))
            self.assertEqual(json.loads((run / "state.json").read_bytes()),
                             dict(before, endpoint="crusoe/fp4", iterations=4))
            self.assertEqual((run / "2/work/src/main.c").read_bytes(), snapshot)
            self.assertEqual(journal.read_bytes(), previous)
            worker.assert_not_called()

    def test_resume_rejects_bad_route_without_partial_update(self):
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint=crusoe/fp4 effort=high -- work",
                   stages=[dict(tasks=["part"], scope=["src/"])] * 2)
        plan = self.root / self.name
        state = self.root / ws.STATE / "runs" / plan.stem / "state.json"
        before = state.read_bytes(), plan.read_bytes()
        for bad in ({}, {"endpoint": None}, {"endpoint": ""}, {"endpoint": "a//b"},
                    {"endpoint": "other", "iterations": -1}, {"model": "other", "endpoint": "other"}):
            with self.assertRaises(p.Failure):
                self.call("resume", bad)
        p.catalog.assert_not_called()
        for code in ("endpoint_unavailable", "network", "unsupported_effort", "tools_unavailable"):
            p.catalog.side_effect = p.Failure(code, ["crusoe/fp4"])
            with self.assertRaisesRegex(p.Failure, code) as err:
                self.call("resume", {"endpoint": "other", "iterations": 4})
            self.assertEqual(err.exception.detail, ["crusoe/fp4"])
            self.assertEqual((state.read_bytes(), plan.read_bytes()), before)
        self.assertEqual(self.call("status")["endpoint"], "crusoe/fp4")

    def test_resume_endpoint_requires_active_openrouter_plan(self):
        self.start("$orchestrator sol work")
        with self.assertRaisesRegex(p.Failure, "endpoint_requires_openrouter"):
            self.call("resume", {"endpoint": "stepfun/fp8"})
        self.start()
        with patch.object(p, "process", side_effect=self.fake):
            self.call("run")
            self.call("accept")
        p.catalog.reset_mock()
        with self.assertRaisesRegex(p.Failure, "already_complete"):
            self.call("resume", {"endpoint": "stepfun/fp8"})
        p.catalog.assert_not_called()

    def test_legacy_plan_resume_checks_original_bytes(self):
        # A v0.11.0 plan and state. Do not generate the expected bytes with
        # the current renderer: a label or whitespace change must break this test.
        self.start(command="$orchestrator model=sol -- work",
                   stages=[dict(tasks=["part"], scope=["src/"])] * 2)
        plan = self.root / self.name
        state_path = self.root / ws.STATE / "runs" / plan.stem / "state.json"
        state = json.loads(state_path.read_bytes())
        self.assertEqual(state.pop("plan_language"), "en")
        ws.save(state_path, state)
        legacy = """# work

Исполнитель openai / sol, effort=high, iterations=3

Статус — ready

## Этап 1

Область — src/

- [ ] T1. part

- [ ] CP1. Принято оркестратором

## Этап 2

Область — src/

- [ ] T1. part

- [ ] CP2. Принято оркестратором
""".encode()
        plan.write_bytes(legacy)
        self.assertEqual(self.call("status")["status"], "ready")
        self.call("resume", {"iterations": 4})
        updated = legacy.replace(b"iterations=3", b"iterations=4")
        self.assertEqual(plan.read_bytes(), updated)
        plan.write_bytes(updated.replace(b"[ ] CP1", b"[x] CP1"))
        with self.assertRaisesRegex(p.Failure, "plan_changed"):
            self.call("status")

    def test_english_protocol_preserves_task_language(self):
        for task in ("Check the screen", "Проверь экран"):
            with self.subTest(task=task):
                command = f"$orchestrator model=sol effort=medium -- {task}"
                self.assertEqual(self.call("parse", {"command": command})["task"], task)
                self.start(command, stages=[dict(tasks=[task], scope=["src/"])] * 2)
                plan = (self.root / self.name).read_text(encoding="utf-8")
                self.assertIn("## Stage 1", plan)
                self.assertIn("Accepted by the orchestrator", plan)
                self.assertIn(task, plan)
                delegated = self.call("run")
                self.assertEqual(delegated["model"], "sol")
                self.assertEqual(delegated["effort"], "medium")
                self.assertIn("Complete stage 1", delegated["message"])
                self.assertIn(task, delegated["message"])
                self.assertNotRegex(delegated["message"].replace(task, ""), "[А-Яа-яЁё]")

    def test_resume_protects_plan_during_catalog_and_write_failure(self):
        self.start(stages=[dict(tasks=["part"], scope=["src/"])] * 2)
        plan = self.root / self.name
        original = plan.read_bytes()
        before = self.call("status")
        def edit(*args, **kwargs):
            plan.write_bytes(original + b"edit")
            return dict(INFO, endpoint="stepfun/fp8")
        p.catalog.side_effect = edit
        with self.assertRaisesRegex(p.Failure, "plan_changed"):
            self.call("resume", {"endpoint": "stepfun/fp8"})
        self.assertEqual(plan.read_bytes(), original + b"edit")
        plan.write_bytes(original)
        self.assertEqual(self.call("status"), before)
        p.catalog.side_effect = None
        p.catalog.return_value = dict(INFO, endpoint="stepfun/fp8")
        atomic = ws.atomic
        def fail_plan(path, content):
            if path == plan:
                raise OSError("read-only plan")
            atomic(path, content)
        with patch.object(ws, "atomic", side_effect=fail_plan), self.assertRaises(OSError):
            self.call("resume", {"endpoint": "stepfun/fp8", "iterations": 4})
        self.assertEqual(self.call("status"), before)

    def test_endpoint_persists_across_fix_and_resume(self):
        tag = "crusoe/fp4"
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint={tag} effort=high -- work",
                   stages=[dict(tasks=["part1"], scope=["src/"]), dict(tasks=["part2"], scope=["src/"])])
        self.assertIn("endpoint=" + tag, (self.root / self.name).read_text(encoding="utf-8"))
        p.catalog.return_value = dict(INFO, endpoint=tag, provider_name="Crusoe", quantization="fp4")
        def local(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.assertNotEqual(env[p.KEY], SECRET)
            base = json.loads(next(arg.split("=", 1)[1] for arg in args if ".base_url=" in arg))
            self.assertTrue(base.startswith("http://127.0.0.1:"))
            req = Request(base + "/responses", json.dumps({"model": MODEL}).encode(),
                          {"Authorization": "Bearer " + env[p.KEY]})
            with urlopen(req, timeout=5) as response:
                self.assertEqual(response.status, 200)
            return self.fake(args, prompt, work, env, timeout)
        with patch.object(p, "process", side_effect=local), patch.object(p, "upstream") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = None
            response.readline.return_value = b""
            self.call("run")
            self.call("fix", {"feedback": "retry"})
            self.assertEqual(self.call("resume", {"iterations": 4})["endpoint"], tag)
            self.call("run")
            self.call("accept")
            self.call("run")
        self.assertEqual([c.kwargs["endpoint"] for c in p.catalog.call_args_list], [tag] * 3)
        self.assertEqual(self.call("status")["endpoint"], tag)
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertEqual([json.loads(r)["endpoint"] for r in journal.splitlines()], [tag] * 3)
        self.assertTrue(all(json.loads(r)["provider_seconds"] >= 0 for r in journal.splitlines()))
        self.assertNotIn(SECRET.encode(), journal)

    def test_relay_failure_does_not_inherit_http_200(self):
        tag = "crusoe/fp4"
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint={tag} -- work")
        p.catalog.return_value = dict(INFO, endpoint=tag, provider_name="Crusoe", quantization="fp4")
        def local(args, prompt, work, env, timeout, stats, budget_guard=None):
            base = json.loads(next(arg.split("=", 1)[1] for arg in args if ".base_url=" in arg))
            req = Request(base + "/responses", json.dumps({"model": MODEL}).encode(),
                          {"Authorization": "Bearer " + env[p.KEY]})
            with urlopen(req, timeout=5) as response:
                response.read()
            with self.assertRaises(p.HTTPError) as failure:
                urlopen(req, timeout=5)
            failure.exception.close()
            return 1, b"", b"HTTP 502 overloaded"
        with patch.object(p, "process", side_effect=local) as worker, patch.object(p, "upstream") as connect:
            conn = connect.return_value
            response = conn.getresponse.return_value
            conn.getresponse.side_effect = [response, OSError(SECRET)]
            response.status = 200
            response.getheader.return_value = None
            metadata = {"endpoints": {"available": [{"selected": True, "provider": "Crusoe"}]}}
            event = dict(type="response.completed", response=dict(openrouter_metadata=metadata))
            line = b"data: " + json.dumps(event).encode() + b"\n"
            response.readline.side_effect = [line, line, b""]
            with self.assertRaisesRegex(p.Failure, "network"):
                self.call("run")
            worker.assert_called_once()
        row = json.loads((self.root / ws.STATE / "stats/usage.jsonl").read_bytes())
        self.assertEqual(row["relay_error"], dict(source="relay", request_index=2, phase="headers",
                                                  http_status=None, reason="request_failed"))
        self.assertIsNone(row["http_status"])
        self.assertEqual(row["cli_diagnostic"]["http_status"], 502)
        self.assertEqual(row["last_ok_status"], 200)
        self.assertEqual(row["confirmed_provider"], "Crusoe")
        self.assertEqual((row["requests_started"], row["responses_completed"], row["responses_interrupted"]),
                         (2, 1, 1))
        self.assertNotIn(SECRET, str(row))

    def test_timeout_freezes_inflight_sse(self):
        row = dict(launches=0, retries=0)
        info = dict(INFO, endpoint="crusoe/fp4", provider_name="Crusoe", quantization="fp4")
        p.catalog.return_value = info
        tracker = p.RelayMetrics(row, "Crusoe")
        with patch.object(p, "RelayMetrics", return_value=tracker):
            def timeout(*args, budget_guard=None):
                for n in range(2):
                    index = tracker.start()
                    tracker.phase(index, "stream", 200)
                    if n == 0:
                        tracker.complete(index, "Crusoe")
                        tracker.finish(index)
                raise p.Failure("timeout")
            with patch.object(p, "process", side_effect=timeout), self.assertRaisesRegex(p.Failure, "timeout"):
                p.run(self.root, "work", MODEL, "high", row, lambda: True, endpoint=info["endpoint"])
        tracker.complete(2, "Crusoe")
        tracker.finish(2)
        self.assertNotIn("confirmed_provider", row)
        self.assertEqual(row["confirmation_coverage"], dict(provider="Crusoe", confirmed=1, http_200=2, completed=1))
        self.assertEqual(row["relay_error"]["reason"], "timeout")
        self.assertEqual(row["relay_error"]["phase"], "stream")
        self.assertEqual(row["responses_interrupted"], 1)
        self.assertFalse(row["provider_inflight"])

    def test_pinned_run_requires_routed_response(self):
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint=crusoe/fp4 effort=high -- work")
        p.catalog.return_value = dict(INFO, endpoint="crusoe/fp4", provider_name="Crusoe", quantization="fp4")
        with patch.object(p, "process", side_effect=self.fake), self.assertRaisesRegex(p.Failure, "endpoint_unconfirmed"):
            self.call("run")
        self.assertEqual(self.call("status")["status"], "interrupted")

    def test_missing_endpoint_never_launches(self):
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint=missing -- work")
        p.catalog.side_effect = p.Failure("endpoint_unavailable", ["crusoe/fp4"])
        with patch.object(p, "process") as worker, self.assertRaisesRegex(p.Failure, "endpoint_unavailable"):
            self.call("run")
        worker.assert_not_called()
        p.catalog.assert_called_once()

    def test_pinned_route_rejects_mismatched_metadata(self):
        self.start(f"$orchestrator provider=openrouter model={MODEL} endpoint=crusoe/fp4 -- work")
        p.catalog.return_value = dict(INFO, endpoint="crusoe/fp4", provider_name="Crusoe", quantization="fp4")
        def local(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            base = json.loads(next(arg.split("=", 1)[1] for arg in args if ".base_url=" in arg))
            req = Request(base + "/responses", json.dumps({"model": MODEL}).encode(),
                          {"Authorization": "Bearer " + env[p.KEY]})
            with urlopen(req, timeout=5) as response:
                self.assertEqual(response.read(), b"")
            return 1, b"", b"stream disconnected"
        with patch.object(p, "process", side_effect=local) as worker, patch.object(p, "upstream") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = None
            metadata = {"endpoints": {"available": [{"selected": True, "provider": "Other"}]}}
            event = dict(type="response.completed", response=dict(openrouter_metadata=metadata))
            response.readline.side_effect = [b"data: " + json.dumps(event).encode() + b"\n", b""]
            with self.assertRaisesRegex(p.Failure, "endpoint_mismatch"):
                self.call("run")
            worker.assert_called_once()
        self.assertEqual(self.call("status")["status"], "interrupted")

    def test_catalog(self):
        entry = dict(id=MODEL + ":free", pricing=dict(prompt="0", completion="0"), supported_parameters=["tools"])
        for meta, accepted in [({}, False), ({"supported_efforts": []}, False),
                               ({"supported_efforts": None}, True), ({"supported_efforts": ["high"]}, True)]:
            entry["reasoning"] = meta
            if accepted:
                self.assertIn("high", p.check_model(entry, "high")["efforts"])
            else:
                with self.assertRaisesRegex(p.Failure, "unsupported_effort"):
                    p.check_model(entry, "high")
        entry["reasoning"] = dict(mandatory=True, supported_efforts=None)
        with self.assertRaisesRegex(p.Failure, "unsupported_effort"):
            p.check_model(entry, "none")
        entry["pricing"]["prompt"] = "1"
        with self.assertRaisesRegex(p.Failure, "free_unconfirmed"):
            p.check_model(entry, None)
        self.assertFalse(any("model_reasoning_effort" in s for s in p.arguments(self.root, INFO, None)))

    def test_review_resume_and_stats(self):
        (self.root / ".env").write_text(SECRET)
        (self.root / ".codex").mkdir()
        config = self.root / ".codex/config.toml"
        config.write_bytes(b"model='unchanged'")
        self.start(stages=[dict(tasks=["part1"], scope=["src/"]), dict(tasks=["part2"], scope=["src/"])])
        with patch.object(p, "process", side_effect=self.fake):
            self.call("run")
            self.assertIn("+edited", self.call("diff")["diff"])
            self.assertEqual(self.file.read_bytes(), b"dirty\n")
            self.assertIn("[x] T1", (self.root / self.name).read_text(encoding="utf-8"))
            with self.assertRaisesRegex(p.Failure, "invalid_phase"):
                self.call("run")
            self.call("fix", {"feedback": "retry"})
            self.call("run")
            self.call("accept")
            self.assertEqual(self.file.read_bytes(), b"edited\n")
            self.assertEqual(self.call("status")["stage"], 1)
            self.call("run")
            self.call("accept")
        self.assertEqual(config.read_bytes(), b"model='unchanged'")
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(SECRET, journal)
        rows = [json.loads(line) for line in journal.splitlines()]
        self.assertEqual([r["corrections"] for r in rows], [0, 1, 0])
        self.assertEqual(rows[0]["input_tokens"], 42)
        self.assertIsNone(rows[0]["cost"])
        self.assertIsNone(rows[0]["cached_input_tokens"])

    def test_concurrent_edit_and_lock(self):
        self.start()
        with ws.lock(self.root), self.assertRaisesRegex(p.Failure, "project_busy"):
            self.call("run")
        with patch.object(p, "process", side_effect=self.fake):
            self.call("run")
        self.file.write_bytes(b"new changes")
        with self.assertRaisesRegex(p.Failure, "project_changed"):
            self.call("accept")
        self.assertEqual(self.file.read_bytes(), b"new changes")

    def test_mixed_report_and_conflicting_results(self):
        body = json.dumps(dict(REPORT, summary="nested {example}"))
        for text in ["All steps completed.\n\n" + body, "~~~json\n" + body + "\n~~~"]:
            self.assertEqual(p.extract_report(text)["done"], [1])
        for text in ["plain text", body + body, body[:-1]]:
            with self.assertRaises(ValueError):
                p.extract_report(text)

    def test_fake_success_is_blocked(self):
        self.start()
        stream = b"\n".join(events(REPORT).splitlines()[2:])
        with patch.object(p, "process", return_value=(0, stream, b"")):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["report"]["issues"], ["no_changes", "unverified_build", "unverified_tests"])
        self.assertEqual(result["metrics"]["tests"], "unverified")
        self.assertEqual(result["report"]["check_diagnostics"], {
            "tests": ["no_completed_commands"], "build": ["no_completed_commands"]})
        with self.assertRaisesRegex(p.Failure, "review_required"):
            self.call("accept")
        with self.assertRaisesRegex(p.Failure, "no_changes"):
            self.call("review", {"report": REPORT})
        self.call("fix", {"feedback": "run commands"})
        with patch.object(p, "process", side_effect=self.fake):
            self.assertEqual(self.call("run")["status"], "review")

    def test_reading_a_test_is_not_running_it(self):
        commands = ["Get-Content test.py", "echo pytest", 'echo "text; python -m pytest"',
                    'python -c "import pytest"', "pytest --collect-only"]
        row = {}
        p.interpret(0, events(REPORT, [dict(command=text, exit_code=0) for text in commands]), b"", row)
        self.assertFalse(row["test_evidence"])
        self.assertEqual(row["check_results"], [])

    def test_pytest_invocations_in_powershell(self):
        commands = [
            "& C:/project/.venv/Scripts/python.exe -m pytest -q tests\n# Keep the pytest exit status",
            r'''"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -Command "& 'C:\my project\venv\Scripts\python.exe' -I -B -m pytest -q tests/gui"''',
            "$env:QT_QPA_PLATFORM = 'offscreen'\n$py = 'C:/my project/python.exe'; & $py -B -m pytest -q",
            r".\.venv\Scripts\pytest.exe -q tests",
            r'''pwsh -Command '& ''C:\my project\python.exe'' -m pytest -q' ''',
            r'''pwsh -Command "& `"C:\my project\python.exe`" -m pytest -q"''',
            r'''pwsh -Command "& 'C:\my project\python.exe' -m pytest -q; exit $LASTEXITCODE"''',
        ]
        for command in commands:
            with self.subTest(command=command):
                row = {}
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertTrue(row["test_evidence"])
                self.assertEqual(row["check_results"], [dict(
                    command_index=1, kind="test", tool="pytest", exit_code=0, status="passed")])

    def test_codex_cli_quoted_powershell_events(self):
        # Rendered argv from Codex exec --json, including adjacent quotes and doubled slashes.
        prefix = r'''"C:\\Program Files\\PowerShell\\pwsh.exe" -Command '$env:PYTHONUTF8='"'1'
"'$env:QT_QPA_PLATFORM = '"'offscreen'
& 'C:\\Проект 1\\Scripts\\python.exe' -B -m pytest -q -p no:cacheprovider '''
        commands = [dict(command=prefix + 'tests/gui"', exit_code=0),
                    dict(command=prefix + 'tests; exit $LASTEXITCODE"', exit_code=5),
                    dict(command=prefix + 'tests"', exit_code=1)]
        row = {}
        p.interpret(0, events(REPORT, commands), b"", row)
        self.assertEqual([(c["command_index"], c["tool"], c["exit_code"], c["status"])
                          for c in row["check_results"]],
                         [(1, "pytest", 0, "passed"), (2, "pytest", 5, "failed"), (3, "pytest", 1, "failed")])
        self.assertFalse(row["test_evidence"])

    def test_unmatched_check_explained_without_command_text(self):
        self.start(scope=[])
        commands = [dict(command="echo pytest", exit_code=0),
                    dict(command=f"""pwsh -Command 'python -m pytest {SECRET}""", exit_code=0)]
        report = dict(REPORT, build="skipped")
        with patch.object(p, "process", return_value=(0, events(report, commands), b"")):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["metrics"]["check_results"], [])
        self.assertEqual(result["metrics"]["command_diagnostics"], [
            dict(command_index=2, reason="ambiguous_shell_arguments", command_exit_code=0)])
        self.assertEqual(self.call("status")["report"]["check_diagnostics"], {"tests": ["no_matching_command"]})
        self.assertEqual(self.call("status")["executor_report"], report)
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertNotIn(SECRET.encode(), journal)
        self.assertEqual(json.loads(journal)["check_diagnostics"], result["report"]["check_diagnostics"])

    def test_exit_status_cannot_be_fabricated(self):
        commands = [dict(command="& $unknown -m pytest -q", exit_code=0),
                    dict(command="& 'C:/python.exe' -m pytest; exit 0", exit_code=0),
                    dict(command="pytest tests", exit_code=False)]
        row = {}
        p.interpret(0, events(REPORT, commands), b"", row)
        self.assertFalse(row["test_evidence"])
        self.assertEqual([r["reason"] for r in row["check_results"]],
                         ["unresolved_executable", "combined_command", "missing_exit_code"])
        self.assertTrue(all(c["exit_code"] is None for c in row["check_results"]))
        self.assertEqual(row["check_results"][1]["command_exit_code"], 0)

    def test_mixed_pytest_results_are_reported_and_require_review(self):
        self.start()
        report = dict(REPORT, build="skipped")
        focused = dict(command=f"& 'C:/venv {SECRET}/python.exe' -B -m pytest tests/gui", exit_code=0)
        full = dict(command="& C:/venv/python.exe -m pytest -q", exit_code=1,
                    aggregated_output=f"bash.exe: *** fatal error - NtCreateDirectoryObject(msys): 0xC0000022\n{SECRET}")

        def finish(*args, budget_guard=None):
            self.fake(*args)
            return 0, events(report, [focused, full, focused]), b""

        with patch.object(p, "process", side_effect=finish):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["report"]["issues"], ["unverified_tests"])
        self.assertEqual(self.call("status")["pending_verify"], {"msys.pytest.2": "tests"})
        self.assertEqual(result["report"]["check_diagnostics"], {"tests": ["windows_msys_access_denied"]})
        checks = result["metrics"]["check_results"]
        self.assertEqual(checks, [
            dict(command_index=1, kind="test", tool="pytest", exit_code=0, status="passed", superseded_by=3),
            dict(command_index=2, kind="test", tool="pytest", exit_code=1, status="failed",
                 reason="windows_msys_access_denied"),
            dict(command_index=3, kind="test", tool="pytest", exit_code=0, status="passed"),
        ])
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertEqual(json.loads(journal)["check_results"], checks)
        self.assertNotIn(SECRET.encode(), journal)
        self.assertNotIn(b"NtCreateDirectoryObject", journal)
        self.assertEqual(self.call("review", {"report": report})["status"], "review")

    def test_retry_of_same_check_keeps_both_results(self):
        for command in ['pwsh.exe -Command "python -B test.py"', "bash -lc 'python -m unittest'"]:
            with self.subTest(command=command):
                row = {}
                commands = [dict(command=command, exit_code=code) for code in (1, 0)]
                p.interpret(0, events(REPORT, commands), b"", row)
                self.assertTrue(row["test_evidence"])
                first, second = row["check_results"]
                self.assertEqual((first["status"], first["superseded_by"], second["status"]), ("failed", 2, "passed"))

    def test_compound_command_cannot_confirm_pytest(self):
        row = {}
        commands = [dict(command="pytest tests/gui; Write-Output finished", exit_code=0),
                    dict(command="pytest -q | Out-String", exit_code=0),
                    dict(command="pytest tests/gui; pytest tests/test_settings.py", exit_code=0),
                    dict(command="pytest -q", exit_code=None)]
        p.interpret(0, events(REPORT, commands), b"", row)
        self.assertFalse(row["test_evidence"])
        self.assertEqual([(check["status"], check["exit_code"], check["reason"])
                          for check in row["check_results"]], [
            ("unverified", None, "combined_command"), ("unverified", None, "combined_command"),
            ("unverified", None, "combined_command"), ("unverified", None, "combined_command"),
            ("unverified", None, "missing_exit_code"),
        ])

    def test_cost_delta_separate_from_request_cost(self):
        self.start()
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
        self.assertEqual(self.call("status")["skill_version"], version)
        self.usage.side_effect = [1.01, 1.012]
        with patch.object(p, "process", side_effect=self.fake):
            metrics = self.call("run")["metrics"]
        self.assertEqual(metrics["skill_version"], version)
        self.assertEqual(metrics["key_usage_delta_usd"], 0.002)
        self.assertIsNone(metrics["cost"])

    def test_missing_key(self):
        self.start()
        del os.environ[p.KEY]
        with self.assertRaisesRegex(p.Failure, "missing_key"):
            self.call("run")
        p.catalog.assert_not_called()

    def test_git_index_new_files_and_dirty_worktree(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.root, env=ws.git_env())
        git("init", "-q")
        git("add", "src/main.c")
        staged = git("ls-files", "--stage")
        self.file.write_bytes(b"dirty worktree\n")
        (self.root / ".gitignore").write_bytes(b"hidden.txt\n")
        (self.root / "hidden.txt").write_bytes(b"private")
        (self.root / "src/untracked.c").write_bytes(b"other")
        self.start()

        def edit(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.assertFalse((work / ".git").exists())
            self.assertFalse((work / "hidden.txt").exists())
            self.assertEqual((work / "src/main.c").read_bytes(), self.file.read_bytes())
            self.assertEqual((work / "src/untracked.c").read_bytes(), b"other")
            (work / "src/new.c").write_bytes(b"new")
            return self.fake(args, prompt, work, env, timeout)

        with patch.object(p, "process", side_effect=edit):
            self.call("run")
        self.assertIn("new.c", self.call("diff")["diff"])
        self.call("accept")
        self.assertEqual(git("ls-files", "--stage"), staged)
        self.assertEqual((self.root / "src/new.c").read_bytes(), b"new")
        self.assertEqual((self.root / "src/untracked.c").read_bytes(), b"other")

    def test_secret_in_report_and_malformed_stream(self):
        with self.assertRaisesRegex(p.Failure, "secret_in_result"):
            p.interpret(0, events(dict(REPORT, summary=SECRET)), b"", {})
        with self.assertRaisesRegex(p.Failure, "invalid_events"):
            p.interpret(0, b"broken json", b"", {})
        self.start()
        with patch.object(p, "process", return_value=(0, events(dict(REPORT, summary=SECRET)), b"")), \
                self.assertRaisesRegex(p.Failure, "secret_in_result"):
            self.call("run")
        for path in (self.root / ws.STATE).rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET.encode(), path.read_bytes())

    def test_experiment_role_separation(self):
        for role, provider in (("orchestrator", "openai"), ("executor", "openrouter")):
            self.call("experiment", dict(role=role, provider=provider, mode="C", revision="test"))
        path = self.root / ws.STATE / "stats/experiments.jsonl"
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        self.assertEqual([r["role"] for r in rows], ["orchestrator", "executor"])
        self.assertTrue(all(r["plus_usage"] is None for r in rows))

    def test_transport(self):
        for status, expected, count in [(401, "invalid_key", 1), (402, "quota", 1),
                                        (404, "model_unavailable", 1), (429, "rate_limit", 3),
                                        ("DNS", "network", 3)]:
            with self.subTest(status=status):
                self.start()
                with patch.object(p, "process", return_value=(1, b"", f"{status} {SECRET}".encode())) as proc:
                    with self.assertRaisesRegex(p.Failure, expected) as caught:
                        self.call("run")
                    self.assertNotIn(SECRET, str(caught.exception))
                    self.assertEqual(proc.call_count, count)
                    if expected == "network":
                        self.assertEqual(caught.exception.detail["reason"], "dns")
                        self.assertEqual(caught.exception.detail["source"], "cli")

    def test_partial_network_failure_is_safe_and_not_retried(self):
        self.start()
        failure = dict(type="turn.failed", error=dict(message="stream disconnected " + SECRET))
        stream = events(REPORT).splitlines()[0] + b"\n" + json.dumps(failure).encode()
        with patch.object(p, "process", return_value=(1, stream, b"private text")) as proc, \
                self.assertRaisesRegex(p.Failure, "network") as err:
            self.call("run")
        proc.assert_called_once()
        detail = dict(source="cli", reason="disconnected", partial=True, exit_code=1)
        self.assertEqual(err.exception.detail, detail)
        self.assertEqual(self.call("status")["interruption_detail"], detail)
        stats = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertEqual(json.loads(stats)["detail"], detail)
        self.assertNotIn(SECRET.encode(), stats)
        self.assertNotIn(b"private text", stats)

    def test_timeout_cancel(self):
        with self.assertRaisesRegex(p.Failure, "timeout"):
            p.process([sys.executable, "-c", "import time;time.sleep(10)"], "", self.root,
                      p.isolated_env(self.root), 0.1)
        with patch.object(subprocess.Popen, "communicate", side_effect=KeyboardInterrupt), \
                patch.object(subprocess, "run"), self.assertRaisesRegex(p.Failure, "cancelled"):
            p.process([sys.executable, "-c", "pass"], "", self.root, {}, 1)

    def test_timeout_keeps_completed_checks_but_never_confirms_report(self):
        self.start()
        commands = [dict(command=f"& 'C:/{SECRET}/python.exe' -m pytest", exit_code=0,
                         aggregated_output=SECRET)]
        stream = events(REPORT, commands).splitlines()[0] + b'\n{"type":"item.start'
        def timeout(args, prompt, work, env, remaining, stats=None, budget_guard=None):
            return process([sys.executable, "-c",
                            f"import time; print({stream!r}.decode(), flush=True); time.sleep(20)"],
                           "", work, env, 1)
        process = p.process
        with patch.object(p, "process", side_effect=timeout), self.assertRaisesRegex(p.Failure, "timeout"):
            self.call("run")
        self.assertEqual(self.call("status")["status"], "interrupted")
        journal = (self.root / ws.STATE / "stats/usage.jsonl").read_bytes()
        self.assertNotIn(SECRET.encode(), journal)
        row = json.loads(journal)
        final = json.loads((self.root / ws.STATE / "runs" / self.name / "1/progress.json").read_bytes())
        self.assertEqual((final["status"], final["result"]), ("interrupted", "timeout"))
        self.assertEqual(row["timeout_s"], 3600)
        self.assertEqual(row["commands"], 1)
        self.assertEqual(row["check_results"], [dict(
            command_index=1, kind="test", tool="pytest", exit_code=0, status="passed")])
        self.assertFalse(row["test_evidence"])

    def test_invalid_progress_diagnostic_survives_run_and_recovery(self):
        unsafe_text = "private worker text"
        for done, reason, position, received in (
                ([1, 3], "out_of_sequence", 2, [1, 3]),
                ([1, 2, 3, 4], "out_of_range", 4, [1, 2, 3, 4]),
                ([1, True, unsafe_text], "expected_integer", 2, [1, None, None]),
                (unsafe_text, "expected_list", None, None)):
            with self.subTest(done=done):
                self.start(stages=[dict(tasks=["a", "b", "c"], scope=["src/"])])
                def worker(args, prompt, work, *rest, budget_guard=None):
                    self.fake(args, prompt, work, *rest)
                    checks = work / o.PROGRESS
                    checks.write_bytes(checks.read_bytes().replace(b"[ ] T", b"[x] T"))
                    return 0, events(dict(REPORT, done=done)), b""
                with patch.object(p, "process", side_effect=worker), \
                        self.assertRaisesRegex(p.Failure, "invalid_progress") as error:
                    self.call("run")
                detail = error.exception.detail
                self.assertEqual((detail["reason"], detail["task_count"], detail["saved_done"]), (reason, 3, [1, 2, 3]))
                self.assertEqual(detail.get("position"), position)
                self.assertEqual(detail.get("received_done"), received)
                status = self.call("status")
                self.assertEqual(status["interruption"], "invalid_progress")
                self.assertEqual(status["interruption_detail"], detail)
                self.assertEqual(status["progress"]["result"], "invalid_progress")
                self.assertEqual(status["progress"]["interruption_detail"], detail)
                self.assertNotIn(unsafe_text, str(status))
                usage = self.root / ws.STATE / "stats/usage.jsonl"
                row = json.loads(usage.read_bytes().splitlines()[-1])
                self.assertEqual((row["result"], row["detail"]), ("invalid_progress", detail))
                self.assertNotIn(unsafe_text.encode(), usage.read_bytes())
                with self.assertRaisesRegex(p.Failure, "review_required"):
                    self.call("accept")
                review = self.call("review")
                self.assertEqual(review["report"]["interruption_detail"], detail)
                self.assertEqual(review["changes"]["paths"], ["src/main.c"])

    def test_untrusted_progress_and_scope(self):
        self.start(stages=[dict(tasks=["test"], scope=[])] * 2)
        with patch.object(p, "process", side_effect=self.fake), self.assertRaisesRegex(p.Failure, "outside_scope"):
            self.call("run")
        self.assertEqual(self.file.read_bytes(), b"dirty\n")
        plan = self.root / self.name
        plan.write_bytes(plan.read_bytes().replace(b"[ ] CP1", b"[x] CP1"))
        with self.assertRaisesRegex(p.Failure, "plan_changed"):
            self.call("accept")

    def test_recover_timeout_without_executor(self):
        self.start(stages=[dict(tasks=["first"], scope=["src/"])] * 2)
        def timeout(*args, budget_guard=None):
            self.fake(*args)
            raise p.Failure("timeout")
        with patch.object(p, "process", side_effect=timeout) as worker:
            with self.assertRaisesRegex(p.Failure, "timeout"):
                self.call("run")
            with self.assertRaisesRegex(p.Failure, "review_required"):
                self.call("accept")
            folder = self.root / ws.STATE / "runs" / Path(self.name).stem / "1"
            for side in ("base", "work"):
                cache = folder / side / ".pytest_cache"
                cache.mkdir()
                (cache / "nodeids").write_text(side)
            result = self.call("review")
            self.assertEqual(result["report"]["reason"], "timeout")
            self.assertEqual(result["report"]["tests"], "unverified")
            self.assertEqual(result["changes"]["paths"], ["src/main.c"])
            self.assertNotIn(".pytest_cache", self.call("diff")["diff"])
            self.assertEqual(self.file.read_bytes(), b"dirty\n")
            (folder / "work/src/main.c").write_bytes(b"tamper")
            with self.assertRaisesRegex(p.Failure, "review_changed"):
                self.call("accept")
            (folder / "work/src/main.c").write_bytes(b"edited\n")
            self.call("accept")
            self.assertEqual(worker.call_count, 1)
            self.assertEqual(self.file.read_bytes(), b"edited\n")
            self.assertFalse((self.root / ".pytest_cache").exists())

    def test_candidate_remains_verifiable_when_rename_is_denied(self):
        dependency = self.root / "shared.py"
        dependency.write_bytes(b"old dependency\n")
        self.start(required_checks={"K": "tests"})
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        rename = Path.rename
        denied = PermissionError(13, "private OS error message")
        denied.winerror = 5

        def denied_rename(path, target):
            if path.name == "candidate-1":
                raise denied
            return rename(path, target)

        with patch.object(Path, "rename", denied_rename), patch.object(p, "process", side_effect=self.fake) as worker:
            result = self.call("run")
            self.assertEqual(worker.call_count, 1)
        digest = result["changes"]["digest"]
        self.assertEqual(result["status"], "awaiting_verify")
        self.assertEqual(result["snapshot_warning"], dict(operation="promote_candidate",
                         category="PermissionError", errno=13, winerror=5))
        self.assertEqual(self.root / result["work_path"], folder / "candidate-1")
        self.assertFalse((folder / "work").exists())
        self.assertIn("+edited", self.call("diff")["diff"])
        status = self.call("status")
        self.assertEqual(status["snapshot_warning"], status["progress"]["snapshot_warning"])
        self.assertNotIn("private OS error", str(status))
        with self.assertRaisesRegex(p.Failure, "verify_required"):
            self.call("accept")
        dependency.write_bytes(b"new dependency\n")
        refreshed = self.call("refresh-base", dict(digest=digest, paths=["shared.py"], reason="host update"))
        digest = refreshed["changes"]["digest"]
        self.assertEqual((folder / "candidate-1/shared.py").read_bytes(), dependency.read_bytes())
        check = dict(id="K", digest=digest)
        self.call("host-check", dict(check, event="start", command="pytest", unsandboxed=True))
        self.call("host-check", dict(check, event="finish", exit_code=0, summary="75 passed"))
        verified = self.call("verify", dict(digest=digest, reason="host", checks=["recorded"],
                                           report=dict(REPORT, build="skipped")))
        snapshot = json.loads((self.root / verified["report"]["verify_report"]).read_bytes())
        self.assertEqual(snapshot["work_path"], result["work_path"])
        self.assertEqual(self.call("accept")["transferred_paths"], ["src/main.c"])
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        self.assertNotIn("work_path", self.call("status"))

    def test_archive_denial_keeps_old_work_and_uses_new_candidate(self):
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        with patch.object(p, "process", side_effect=self.fake):
            self.call("run")
        self.call("fix", dict(feedback="revise"))
        rename = Path.rename

        def denied_rename(path, target):
            if path == folder / "work":
                raise PermissionError(13, "archive denied")
            return rename(path, target)

        def correction(args, prompt, sandbox, *rest, budget_guard=None):
            code, events_data, log = self.fake(args, prompt, sandbox, *rest)
            (sandbox / "src/main.c").write_bytes(b"revised\n")
            return code, events_data, log

        with patch.object(Path, "rename", denied_rename), patch.object(p, "process", side_effect=correction):
            result = self.call("run")
        self.assertEqual(result["snapshot_warning"]["operation"], "archive_work")
        self.assertEqual((folder / "work/src/main.c").read_bytes(), b"edited\n")
        self.assertIn("+revised", self.call("diff")["diff"])
        self.call("accept")
        self.assertEqual(self.file.read_bytes(), b"revised\n")

    def test_review_recovers_verified_readonly_candidate_from_older_run(self):
        self.start(readonly=True, scope=[], required_checks={"G": "tests"})
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        report = dict(REPORT, build="skipped", tests="skipped")
        with patch.object(p, "process", return_value=(0, events(report, []), b"")):
            self.call("run")
        (folder / "work").rename(folder / "candidate-1")
        path = folder.parent / "state.json"
        state = json.loads(path.read_bytes())
        state.update(status="interrupted", interruption="interrupted")
        for field in ("report", "changes"):
            state.pop(field)
        ws.save(path, state)
        candidate_file = folder / "candidate-1/src/main.c"
        candidate_file.unlink()
        with self.assertRaisesRegex(p.Failure, "snapshot_unverified"):
            self.call("review")
        self.assertEqual(self.call("status")["status"], "interrupted")
        candidate_file.write_bytes(self.file.read_bytes())
        self.assertEqual(self.call("diff"), {"diff": ""})
        reviewed = self.call("review")
        self.assertEqual(reviewed["changes"]["paths"], [])
        self.assertEqual(reviewed["report"]["status"], "interrupted")
        self.assertEqual(self.root / reviewed["work_path"], folder / "candidate-1")
        with self.assertRaisesRegex(p.Failure, "verify_required"):
            self.call("accept")
        digest = reviewed["changes"]["digest"]
        self.call("host-check", dict(id="G", digest=digest, event="start", command="pytest", unsandboxed=True))
        self.call("host-check", dict(id="G", digest=digest, event="finish", exit_code=0, summary="75 passed"))
        self.call("verify", dict(digest=digest, reason="independent", checks=["recorded"],
                                 report=dict(REPORT, build="skipped")))
        self.assertEqual(self.call("accept")["transferred_paths"], [])

    def test_outside_scope_recheck_and_direct_feedback(self):
        self.start()
        def outside(args, prompt, work, *rest, budget_guard=None):
            (work / "extra").write_bytes(b"unexpected")
            return self.fake(args, prompt, work, *rest)
        with patch.object(p, "process", side_effect=outside), self.assertRaises(p.Failure) as err:
            self.call("run")
        self.assertEqual(err.exception.detail, ["extra"])
        with self.assertRaisesRegex(p.Failure, "outside_scope"):
            self.call("review")
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        (folder / "work/extra").unlink()
        self.call("fix", {"feedback": "Use TOMLKit"})
        def correction(args, prompt, work, *rest, budget_guard=None):
            self.assertIn("Use TOMLKit", prompt)
            self.assertEqual((work / "src/main.c").read_bytes(), b"edited\n")
            (work / ".pytest_cache").mkdir()
            (work / ".pytest_cache/nodeids").write_text("noise")
            return self.fake(args, prompt, work, *rest)
        with patch.object(p, "process", side_effect=correction):
            result = self.call("run")
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["metrics"]["corrections"], 1)
        self.assertFalse((folder / "work/.pytest_cache").exists())

    def test_read_scope_and_progress(self):
        self.start(read_scope=["rules.txt"])
        (self.root / "private.txt").write_text("local")
        (self.root / "rules.txt").write_text("rules")
        def limited(args, prompt, work, *rest, budget_guard=None):
            self.assertFalse((work / "private.txt").exists())
            self.assertTrue((work / "rules.txt").exists())
            return self.fake(args, prompt, work, *rest)
        with patch.object(p, "process", side_effect=limited):
            self.call("run")
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        event = json.loads((folder / "progress.json").read_bytes())
        self.assertEqual(event["attempt"], 1)
        self.assertNotIn("rules.txt", str(event))
        (self.root / "rules.txt").write_text("different")
        with self.assertRaisesRegex(p.Failure, "project_changed"):
            self.call("accept")

    def test_partial_and_retry(self):
        self.start(stages=[dict(tasks=["first", "second"], scope=["src/"])] * 2)
        def interrupt(args, prompt, work, *rest, budget_guard=None):
            progress = work / o.PROGRESS
            progress.write_bytes(b"\xef\xbb\xbf" + progress.read_bytes().replace(b"[ ] T1", b"[X] T1") + b"\r\n")
            (work / "src/main.c").write_bytes(b"half")
            raise p.Failure("cancelled")
        with patch.object(p, "process", side_effect=interrupt), self.assertRaisesRegex(p.Failure, "cancelled"):
            self.call("run")
        self.assertEqual(self.call("status")["done"], [1])
        def finish(args, prompt, work, *rest, budget_guard=None):
            self.assertEqual((work / "src/main.c").read_bytes(), b"half")
            self.assertIn("[x] T1", prompt)
            return 0, events(dict(REPORT, done=[1, 2])), b""
        with patch.object(p, "process", side_effect=finish):
            self.call("run")
        self.call("accept")

    def test_resume_limit_is_absolute_and_persisted(self):
        self.start("$orchestrator sol iterations=1 work", stages=[dict(tasks=["part"], scope=[])] * 2)
        self.call("run")
        self.call("report", {"report": REPORT})
        self.call("fix", {"feedback": "retry"})
        self.call("run")
        self.call("report", {"report": dict(REPORT, tests="failed")})
        command = f"$orchestrator plan={self.name}"
        self.assertEqual(o.parse(command), {"plan": self.name})
        self.assertEqual(o.parse(command + " iterations=2"), {"plan": self.name, "iterations": 2})
        for bad in (" iterations=-1", " iterations=０", " model=sol", " -- new task"):
            with self.assertRaises(p.Failure):
                o.parse(command + bad)
        with self.assertRaisesRegex(p.Failure, "correction_limit"):
            self.call("fix", {"feedback": "fix tests"})
        before = self.call("status")
        for bad in (0, -1, True, 2.5, None, " 3", "１"):
            with self.assertRaises(p.Failure):
                self.call("resume", {"iterations": bad})
        self.assertEqual(self.call("status"), before)
        self.assertEqual(self.call("resume", {"iterations": 2}), dict(before, iterations=2))
        self.assertIn("iterations=2", (self.root / self.name).read_text(encoding="utf-8"))
        self.call("fix", {"feedback": "fix tests"})
        self.assertEqual(self.call("status")["corrections"], 2)
        self.call("run")
        self.call("report", {"report": REPORT})
        with self.assertRaisesRegex(p.Failure, "correction_limit"):
            self.call("fix", {"feedback": "one more"})
        self.call("accept")
        self.assertEqual(self.call("status")["corrections"], 0)
        self.assertEqual(self.call("status")["iterations"], 2)

    def blocked_stage(self, report):
        self.start(stages=[dict(tasks=["code", "test"], scope=["src/"])] * 2)
        def finish(args, prompt, work, *rest, budget_guard=None):
            self.assertIn('"done":[1, 2]', prompt)
            self.fake(args, prompt, work, *rest)
            return 0, events(report), b""
        with patch.object(p, "process", side_effect=finish):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.call("status")["executor_report"], report)
        return self.root / ws.STATE / "runs" / Path(self.name).stem

    def test_incomplete_done_and_local_review(self):
        run = self.blocked_stage(REPORT)
        before = self.call("status")
        self.assertEqual(before["report"]["issues"], ["incomplete_done"])
        self.assertEqual(before["report"]["expected_done"], [1, 2])
        self.assertEqual(before["report"]["missing_done"], [2])
        self.assertEqual(before["done"], [1])
        del os.environ[p.KEY]
        with self.assertRaisesRegex(p.Failure, "independent_report_required"):
            self.call("review")
        with self.assertRaisesRegex(p.Failure, "review_required"):
            self.call("accept")
        for bad in (REPORT, dict(REVIEW, status="blocked"), dict(REVIEW, done=[2]),
                    dict(REVIEW, summary=" "), dict(REVIEW, tests="unverified"), dict(REVIEW, tests="failed")):
            with self.assertRaises(p.Failure):
                self.call("review", {"report": bad})
        self.assertEqual(self.call("status"), before)
        with patch.object(p, "run") as worker:
            result = self.call("review", {"report": REVIEW})
            worker.assert_not_called()
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["executor_report"], REPORT)
        self.assertEqual(self.call("status")["done"], [1, 2])
        self.assertEqual(self.call("status")["corrections"], 0)
        self.assertEqual(self.file.read_bytes(), b"dirty\n")
        self.assertEqual(self.call("accept")["status"], "ready")
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        history = json.loads((run / "state.json").read_bytes())["history"]
        self.assertEqual(history[0]["executor_report"], REPORT)
        self.assertEqual(history[0]["report"]["role"], "orchestrator")
        self.assertEqual(history[0]["report"]["summary"], REVIEW["summary"])
        self.assertEqual(self.call("status")["stage"], 1)

    def test_verify_records_host_checks_and_accepts_without_worker(self):
        original = dict(REVIEW, status="blocked", tests="skipped", summary="Host venv inaccessible")
        run = self.blocked_stage(original)
        before = self.call("status")
        payload = dict(digest=before["changes"]["digest"], reason="Venv inaccessible in worker isolation",
                       report=REVIEW, unsandboxed=True, checks=[
                           dict(kind="tests", command="python -m pytest -q", exit_code=0, summary="193 passed"),
                           dict(kind="other", command="ruff check src", exit_code=0, summary="All checks passed"),
                       ])
        del os.environ[p.KEY]
        with patch.object(p, "run") as worker:
            for bad, error in [
                (dict(payload, digest="stale"), "review_changed"),
                (dict(payload, checks=payload["checks"][1:]), "missing_local_check"),
                (dict(payload, checks=[dict(payload["checks"][0], exit_code=1)]), "local_check_failed"),
                (dict(payload, report=dict(REVIEW, done=[1])), "independent_checks_required"),
            ]:
                with self.assertRaisesRegex(p.Failure, error):
                    self.call("verify", bad)
            self.assertEqual(self.call("status"), before)
            review = self.call("verify", payload)
            evidence = review["report"]["local_verification"]
            expected_checks = [dict(c, self_reported=True, unsandboxed=True) for c in payload["checks"]]
            self.assertEqual(evidence, dict(digest=payload["digest"], reason=payload["reason"], checks=expected_checks))
            saved = self.call("status")
            self.assertEqual(saved["report"], review["report"])
            self.assertEqual(saved["corrections"], before["corrections"])
            target = run / "1/work/src/main.c"
            target.write_bytes(b"changed after verification")
            with self.assertRaisesRegex(p.Failure, "review_changed"):
                self.call("accept")
            target.write_bytes(b"edited\n")
            self.assertEqual(self.call("accept")["status"], "ready")
            worker.assert_not_called()
        history = json.loads((run / "state.json").read_bytes())["history"]
        self.assertEqual(history[0]["executor_report"], original)
        self.assertEqual(history[0]["report"]["local_verification"], evidence)
        self.assertEqual(self.file.read_bytes(), b"edited\n")

    def test_verify_enriches_existing_openrouter_review(self):
        self.start()
        original = dict(REPORT, build="skipped", tests="skipped")
        def finish(*args, budget_guard=None):
            self.fake(*args)
            return 0, events(original, []), b""
        with patch.object(p, "process", side_effect=finish):
            initial = self.call("run")
        self.assertEqual(initial["status"], "review")
        result = self.call("verify", dict(
            digest=initial["changes"]["digest"], reason="Host-only tests",
            report=dict(original, tests="passed"), unsandboxed=True, checks=[
                dict(kind="tests", command="pytest", exit_code=0, summary="1 passed")]))
        self.assertEqual(result["executor_report"], original)
        self.assertEqual(self.call("accept")["status"], "complete")

    def test_partial_report_does_not_overwrite_checklist_or_hide_failed_tests(self):
        self.start(stages=[dict(tasks=["code", "test"], scope=["src/"])])
        report = dict(REPORT, tests="failed", build="skipped")
        def finish(args, prompt, work, *rest, budget_guard=None):
            progress = work / o.PROGRESS
            progress.write_bytes(progress.read_bytes().replace(b"[ ]", b"[x]"))
            self.fake(args, prompt, work, *rest)
            return 0, events(report), b""
        with patch.object(p, "process", side_effect=finish):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["report"]["issues"], ["incomplete_done", "failed_tests"])
        self.assertEqual(result["report"]["missing_done"], [2])
        self.assertEqual(self.call("status")["done"], [1, 2])
        self.assertEqual(self.call("status")["executor_report"], report)

    def test_unverified_result_requires_proof_and_preserves_claims(self):
        self.start()
        def edit(*args, budget_guard=None):
            self.fake(*args)
            return 0, b"\n".join(events(REPORT).splitlines()[2:]), b""
        with patch.object(p, "process", side_effect=edit):
            result = self.call("run")
        self.assertEqual(result["report"]["tests"], "unverified")
        self.assertEqual(self.call("status")["done"], [])
        with self.assertRaisesRegex(p.Failure, "recheck_build"):
            self.call("review", {"report": dict(REPORT, build="skipped")})
        self.assertEqual(self.call("review", {"report": REPORT})["executor_report"], REPORT)

    def test_legacy_blocked_requires_recheck_on_same_snapshot(self):
        original = dict(REVIEW, tests="failed")
        run = self.blocked_stage(original)
        path = run / "state.json"
        old = json.loads(path.read_bytes())
        old["report"] = old.pop("executor_report")
        ws.save(path, old)
        self.assertEqual(self.call("status")["report"]["issues"], ["failed_tests"])
        with self.assertRaisesRegex(p.Failure, "recheck_tests"):
            self.call("review", {"report": dict(REVIEW, tests="skipped")})
        work = run / "1/work"
        (work / "extra").write_bytes(b"outside")
        with self.assertRaisesRegex(p.Failure, "outside_scope"):
            self.call("review", {"report": REVIEW})
        (work / "extra").unlink()
        target = work / "src/main.c"
        target.write_bytes(b"tamper")
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("review", {"report": REVIEW})
        target.write_bytes(b"edited\n")
        self.file.write_bytes(b"project edited")
        with self.assertRaisesRegex(p.Failure, "project_changed"):
            self.call("review", {"report": REVIEW})
        self.file.write_bytes(b"dirty\n")
        self.assertEqual(json.loads(path.read_bytes()), old)
        self.assertEqual(self.call("review", {"report": REVIEW})["executor_report"], original)
        target.write_bytes(b"after review")
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("accept")
        self.call("fix", {"feedback": "one more change"})
        self.assertEqual(json.loads(path.read_bytes())["previous_reviews"][0]["executor_report"], original)

    def test_no_corrections(self):
        self.start("$orchestrator sol iterations=0 test")
        self.call("run")
        self.call("report", {"report": dict(REPORT, tests="failed")})
        with self.assertRaisesRegex(p.Failure, "correction_limit"):
            self.call("fix", {"feedback": "fix tests"})
        with self.assertRaisesRegex(p.Failure, "review_required"):
            self.call("accept")


class Stage1Defects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.file = self.root / "src/main.c"
        self.file.write_bytes(b"base\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {
            p.KEY: SECRET, "CODEX_HOME": "wrong"}))
        self.enterContext(patch.object(p, "catalog", return_value=INFO))
        self.real_which = p.shutil.which
        self.enterContext(patch.object(p.shutil, "which", return_value=str(Path.cwd().parent / "codex.exe")))
        self.enterContext(patch.object(p, "key_usage", return_value=None))
        self.enterContext(patch.object(p, "probe_mxc", return_value={"status": "passed"}))
        self.enterContext(patch.object(p, "_key_observation", return_value=(
            SimpleNamespace(limit=p.Decimal("10"), limit_remaining=p.Decimal("5"),
                            effective_budget_remaining=None), None)))
        self.enterContext(patch.object(p, "_credits_observation", return_value=(
            SimpleNamespace(total_credits=p.Decimal("100"), total_usage=p.Decimal("0"),
                            balance=p.Decimal("100")), None, True)))
        self.enterContext(_stub_unpinned_route(self))
        self.name = ""

    def call(self, action, data=None):
        return o.handle(self.root, action, self.name, data)

    def start(self, command=None, **extra):
        data = {"command": command or f"$orchestrator provider=openrouter model={MODEL} effort=high -- work",
                "scope": ["src/"], **extra}
        setup = self.call("init", data)
        self.name = setup["plan"] or setup["id"]

    def _run_with_corrupt_checklist(self, corrupt):
        self.start(stages=[dict(tasks=["first", "second"], scope=["src/"])])
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        written, captured = __import__("threading").Event(), __import__("threading").Event()

        def checkpoint_once(sandbox, run_folder, state, row, stop, baseline):
            if not written.wait(5):
                return
            try:
                o.checkpoint(sandbox, run_folder, state, row, baseline, o.activity(sandbox))
            finally:
                captured.set()

        def worker(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            progress = work / o.PROGRESS
            progress.write_text(progress.read_text(encoding="utf-8").replace("[ ] T1", "[x] T1"), encoding="utf-8")
            written.set()
            self.assertTrue(captured.wait(5))
            (work / "src/main.c").write_bytes(b"edited\n")
            corrupt(progress)
            return 0, events(dict(REPORT, done=[1, 2])), b""

        with patch.object(o, "monitor", checkpoint_once), patch.object(p, "process", side_effect=worker):
            return self.call("run"), folder

    def test_defect_a_corrupted_checklist_preserves_work_and_blocks(self):
        def replace_with_dir(path):
            path.unlink()
            path.mkdir()
            (path / "nested.txt").write_text("x", encoding="utf-8")

        cases = [
            ("extra_line", lambda path: path.write_text(path.read_text(encoding="utf-8") + "extra note\n", encoding="utf-8")),
            ("deleted", lambda path: path.unlink()),
            ("bad_encoding", lambda path: path.write_bytes(b"\xff\xfe\x80\x81")),
            ("directory", replace_with_dir),
        ]
        for label, corrupt in cases:
            with self.subTest(case=label):
                result, folder = self._run_with_corrupt_checklist(corrupt)
                self.assertEqual(result["status"], "blocked")
                self.assertIn("invalid_checklist", result["report"]["issues"])
                self.assertIn("+edited", self.call("diff")["diff"])
                self.assertEqual(self.call("status")["done"], [1])
                self.assertEqual((folder / "work/src/main.c").read_bytes(), b"edited\n")
                reviewed = self.call("review", {"report": REVIEW})
                self.assertEqual(reviewed["status"], "review")
                self.call("fix", {"feedback": "repair checklist"})
                self.assertEqual(self.call("status")["status"], "ready")

    def test_defect_a_secret_and_symlink_still_rejected(self):
        self.start()
        def write_secret(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_text(SECRET, encoding="utf-8")
            (work / o.PROGRESS).unlink()
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=write_secret), \
                self.assertRaisesRegex(p.Failure, "secret_in_workspace"):
            self.call("run")

        # Verify unsafe_link is never swallowed as invalid_checklist even if OS forbids symlinks.
        self.start()
        real_lstat = Path.lstat
        def fake_lstat(path, *args, **kwargs):
            meta = real_lstat(path, *args, **kwargs)
            if path.name == o.PROGRESS:
                return os.stat_result((0o120777, *meta[1:]))
            return meta
        def noop(args, prompt, work, *rest, budget_guard=None):
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=noop), patch.object(Path, "lstat", fake_lstat), \
                self.assertRaisesRegex(p.Failure, "unsafe_link"):
            self.call("run")

        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "real.md"
            target.write_text("- [x] T1. work\n", encoding="utf-8")
            self.start()
            def link_checklist(args, prompt, work, *rest, budget_guard=None):
                progress = work / o.PROGRESS
                progress.unlink()
                try:
                    progress.symlink_to(target)
                except OSError:
                    self.skipTest("symlinks unavailable")
                return 0, events(REPORT), b""
            with patch.object(p, "process", side_effect=link_checklist), \
                    self.assertRaisesRegex(p.Failure, "unsafe_link"):
                self.call("run")

    def test_defect_b_excluded_writes_in_scope_preserved_and_blocked(self):
        self.assertFalse(ws.eligible("src/secrets_manager.c"))
        self.assertFalse(ws.eligible("src/build/gen.h"))
        self.assertFalse(ws.eligible(".env"))
        self.assertFalse(ws.eligible("credentials.json"))
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / "src/secrets_manager.c").write_text("int init_secrets(void);\n", encoding="utf-8")
            (work / "src/build").mkdir()
            (work / "src/build/gen.h").write_text("#define GEN 1\n", encoding="utf-8")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("excluded_write", result["report"]["issues"])
        self.assertEqual(result["report"]["ignored_writes"], ["src/build/gen.h", "src/secrets_manager.c"])
        self.assertEqual((folder / "excluded-1/src/secrets_manager.c").read_text(encoding="utf-8"),
                         "int init_secrets(void);\n")
        self.assertEqual((folder / "excluded-1/src/build/gen.h").read_text(encoding="utf-8"),
                         "#define GEN 1\n")
        self.assertFalse((folder / "work/src/secrets_manager.c").exists())
        self.assertFalse((folder / "work/src/build/gen.h").exists())
        self.call("review", {"report": dict(REPORT, summary="Reviewed without excluded files")})
        self.call("accept")
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        self.assertFalse((self.root / "src/secrets_manager.c").exists())
        self.assertFalse((self.root / "src/build/gen.h").exists())

    def test_defect_b_secret_in_excluded_in_scope_rejected(self):
        self.start()
        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / "src/secrets_manager.c").write_text(SECRET, encoding="utf-8")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=worker), \
                self.assertRaisesRegex(p.Failure, "secret_in_workspace"):
            self.call("run")
        for path in (self.root / ws.STATE).rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET.encode(), path.read_bytes())

    def test_defect_b_caches_and_tool_dirs_do_not_block(self):
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            for rel in ("__pycache__/mod.pyc", "src/__pycache__/a.pyc", ".pytest_cache/nodeids",
                        ".git/HEAD", ".agents/extra.md", ".codex/tmp.toml", ".env"):
                target = work / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("noise", encoding="utf-8")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["report"]["ignored_writes"], [
            ".agents/", ".codex/", ".env", ".git/",
            ".pytest_cache/", "__pycache__/", "src/__pycache__/",
        ])
        self.assertEqual(result["report"]["ignored_writes_total"], 7)
        self.assertFalse((folder / "excluded-1").exists())

    def _init_git(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, env=ws.git_env(), check=True)
        (self.root / ".gitignore").write_bytes(b"*.o\n")
        subprocess.run(["git", "add", ".gitignore", "src/main.c"], cwd=self.root, env=ws.git_env(), check=True)

    def test_defect_c_git_ignored_artifacts_filtered_everywhere(self):
        self._init_git()
        dep = self.root / "shared.py"
        dep.write_bytes(b"v1\n")
        self.start(required_checks={"K": "tests"})
        folder = self.root / ws.STATE / "runs" / self.name / "1"

        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / "main.o").write_bytes(b"obj")
            (work / "src/helper.o").write_bytes(b"obj2")
            return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""

        with patch.object(p, "check_budget"), patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["status"], "awaiting_verify")
        changes = result["changes"]
        self.assertEqual(changes["paths"], ["src/main.c"])
        self.assertEqual(changes["ignored_artifacts"], ["main.o", "src/helper.o"])
        self.assertNotIn("main.o", self.call("diff")["diff"])
        self.assertNotIn("helper.o", self.call("diff")["diff"])
        # Digest ignores new gitignored artifacts.
        clean_changes = ws.changes(folder, ["src/"], project_root=self.root)
        (folder / "work/another.o").write_bytes(b"more")
        self.assertEqual(ws.changes(folder, ["src/"], project_root=self.root)["digest"], clean_changes["digest"])
        (folder / "work/another.o").unlink()
        # verify_pause uses the same filter.
        state = json.loads((self.root / ws.STATE / "runs" / self.name / "state.json").read_bytes())
        state["budget_pause"] = dict(stage=0, attempt=1, stage_attempt=1, project_signature=None,
                                     snapshot="work", digest=changes["digest"], done=state["done"],
                                     fix_done=state.get("fix_done", []))
        o.verify_pause(self.root, folder, state)
        # refresh-base uses the same filter.
        dep.write_bytes(b"v2\n")
        refreshed = self.call("refresh-base", dict(digest=changes["digest"], paths=["shared.py"], reason="dep"))
        self.assertEqual(refreshed["changes"]["ignored_artifacts"], ["main.o", "src/helper.o"])
        new_digest = refreshed["changes"]["digest"]
        self.call("host-check", dict(id="K", digest=new_digest, event="start", command="pytest", unsandboxed=True))
        self.call("host-check", dict(id="K", digest=new_digest, event="finish", exit_code=0, summary="ok"))
        self.call("verify", dict(digest=new_digest, reason="ok", checks=["recorded"], report=dict(REPORT, build="skipped")))
        receipt = self.call("accept")
        self.assertEqual(receipt["transferred_paths"], ["src/main.c"])
        self.assertFalse((self.root / "main.o").exists())
        self.assertFalse((self.root / "src/helper.o").exists())

    def test_defect_c_worker_gitignore_edits_have_no_effect(self):
        self._init_git()
        self.start()
        def try_hide(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / ".gitignore").write_bytes(b"escape.c\n")
            (work / "escape.c").write_bytes(b"bad\n")
            (work / "main.o").write_bytes(b"obj")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=try_hide), \
                self.assertRaises(p.Failure) as err:
            self.call("run")
        self.assertEqual(err.exception.code, "outside_scope")
        self.assertIn("escape.c", err.exception.detail)
        self.assertNotIn("main.o", err.exception.detail)

    def test_defect_c_non_git_project_unchanged(self):
        (self.root / ".gitignore").write_bytes(b"*.o\n")
        self.start()
        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "main.o").write_bytes(b"obj")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=worker), \
                self.assertRaisesRegex(p.Failure, "outside_scope"):
            self.call("run")

    def test_defect_c_existing_tracked_ignored_file_still_tracked(self):
        self._init_git()
        tracked = self.root / "src/kept.o"
        tracked.write_bytes(b"old\n")
        subprocess.run(["git", "add", "-f", "src/kept.o"], cwd=self.root, env=ws.git_env(), check=True)
        self.start()
        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/kept.o").write_bytes(b"new\n")
            return 0, events(REPORT), b""
        with patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["changes"]["paths"], ["src/kept.o"])
        self.assertNotIn("ignored_artifacts", result["changes"])

    def test_review1_platformio_and_cargo_artifacts_in_scope_do_not_block(self):
        (self.root / "fw/src").mkdir(parents=True)
        (self.root / "fw/src/main.c").write_bytes(b"base\n")
        self.start(scope=["fw/"])
        folder = self.root / ws.STATE / "runs" / self.name / "1"

        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "fw/src/main.c").write_bytes(b"edited\n")
            for rel in ("fw/.pio/build/env/firmware.bin", "fw/.pio/core/app.json", "fw/target/debug/app"):
                target = work / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"artifact")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["report"]["ignored_writes"], ["fw/.pio/", "fw/target/"])
        self.assertEqual(result["report"]["ignored_writes_total"], 3)
        self.assertFalse((folder / "excluded-1").exists())

    def test_review1_gitignored_excluded_in_scope_does_not_block_but_private_still_blocks(self):
        self._init_git()
        (self.root / ".gitignore").write_bytes(b"*.o\nsrc/build/\nsrc/secrets_manager.c\n")
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name / "1"

        def worker_ignored(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / "src/build").mkdir()
            (work / "src/build/gen.h").write_text("#define GEN 1\n", encoding="utf-8")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker_ignored):
            result = self.call("run")
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["report"]["ignored_writes"], ["src/build/gen.h"])
        self.assertFalse((folder / "excluded-1").exists())

        self.start()
        folder2 = self.root / ws.STATE / "runs" / self.name / "1"

        def worker_private(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            (work / "src/secrets_manager.c").write_text("int init(void);\n", encoding="utf-8")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker_private):
            result2 = self.call("run")
        self.assertEqual(result2["status"], "blocked")
        self.assertIn("excluded_write", result2["report"]["issues"])
        self.assertTrue((folder2 / "excluded-1/src/secrets_manager.c").is_file())

    def test_review2_symlink_in_node_modules_and_excluded_paths_do_not_crash(self):
        (self.root / "fw/src").mkdir(parents=True)
        (self.root / "fw/src/main.c").write_bytes(b"base\n")
        self.start(scope=["fw/"])
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        real_lstat = Path.lstat
        real_os_lstat = os.lstat

        def is_mock_link(path):
            s = str(path).replace("\\", "/")
            return s.endswith("fw/node_modules/.bin/cli") or s.endswith("fw/build/sym")

        def fake_lstat(path, *args, **kwargs):
            meta = real_lstat(path, *args, **kwargs)
            if is_mock_link(path):
                return os.stat_result((0o120777, *meta[1:]))
            return meta

        def fake_os_lstat(path, *args, **kwargs):
            meta = real_os_lstat(path, *args, **kwargs)
            if is_mock_link(path):
                return os.stat_result((0o120777, *meta[1:]))
            return meta

        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "fw/src/main.c").write_bytes(b"edited\n")
            for rel in ("fw/node_modules/.bin/cli", "fw/build/sym"):
                target = work / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("target", encoding="utf-8")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker), \
                patch.object(Path, "lstat", fake_lstat), patch.object(os, "lstat", fake_os_lstat):
            result = self.call("run")
        # fw/node_modules/.bin/cli does not crash or block; fw/build/sym is name-only (not copied).
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["report"]["ignored_writes"], ["fw/build/sym", "fw/node_modules/"])
        self.assertFalse((folder / "excluded-1").exists())

        # Also test a real OS symlink in git project so check-ignore cannot receive a path behind a link.
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "cli.js"
            target.write_text("console.log(1)\n", encoding="utf-8")
            self._init_git()
            self.start(scope=["fw/"])

            def worker_real_link(args, prompt, work, *rest, budget_guard=None):
                (work / "fw/src/main.c").write_bytes(b"edited\n")
                bin_dir = work / "fw/node_modules/.bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                link = bin_dir / "cli"
                try:
                    link.symlink_to(target)
                except OSError:
                    self.skipTest("symlinks unavailable")
                return 0, events(REPORT), b""

            with patch.object(p, "process", side_effect=worker_real_link):
                result_real = self.call("run")
            self.assertEqual(result_real["status"], "review")
            self.assertEqual(result_real["report"]["ignored_writes"], ["fw/node_modules/"])

    def test_review3_ignored_writes_capped_and_folded(self):
        self.start(scope=["fw/", "src/"])
        (self.root / "fw").mkdir()

        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "src/main.c").write_bytes(b"edited\n")
            for i in range(120):
                p_nm = work / f"fw/node_modules/pkg/file_{i}.js"
                p_nm.parent.mkdir(parents=True, exist_ok=True)
                p_nm.write_text("x", encoding="utf-8")
            for i in range(80):
                (work / f"src/secrets_{i:03d}.c").write_text("int x;\n", encoding="utf-8")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker):
            result = self.call("run")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("excluded_write", result["report"]["issues"])
        ignored = result["report"]["ignored_writes"]
        self.assertLessEqual(len(ignored), 50)
        self.assertEqual(result["report"]["ignored_writes_total"], 200)
        self.assertTrue(result["report"]["ignored_writes_truncated"])
        self.assertIn("fw/node_modules/", ignored)

    def test_review4_legacy_v012_review_with_ignored_artifact(self):
        self._init_git()
        self.start()
        folder = self.root / ws.STATE / "runs" / self.name / "1"
        base, work = folder / "base", folder / "work"
        ws.copy(self.root, base, project=True)
        ws.copy(base, work)
        (work / "src/main.c").write_bytes(b"edited\n")
        (work / "src/helper.o").write_bytes(b"obj\n")
        # Simulate v0.12.0 state where gitignored src/helper.o was recorded in changes without ignored_artifacts.
        legacy_changes = ws.changes(folder, ["src/"], project_root=None)
        self.assertEqual(legacy_changes["paths"], ["src/helper.o", "src/main.c"])
        self.assertNotIn("ignored_artifacts", legacy_changes)
        state_path = folder.parent / "state.json"
        state = json.loads(state_path.read_bytes())
        state.update(status="review", attempt=1, stage_attempt=1, changes=legacy_changes, report=REPORT, done=[1])
        ws.save(state_path, state)
        (work / "src/helper.o").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("accept")
        (work / "src/helper.o").write_bytes(b"obj\n")
        receipt = self.call("accept")
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(receipt["transferred_paths"], ["src/helper.o", "src/main.c"])
        self.assertEqual((self.root / "src/main.c").read_bytes(), b"edited\n")
        self.assertEqual((self.root / "src/helper.o").read_bytes(), b"obj\n")

    def test_stage1_final1_ignored_artifact_after_review_keeps_state_valid(self):
        self._init_git()
        dep = self.root / "shared.py"
        dep.write_bytes(b"v1\n")
        (self.root / "fw/src").mkdir(parents=True)
        (self.root / "fw/src/main.c").write_bytes(b"base\n")
        self.start(scope=["fw/"], required_checks={"K": "tests"})
        folder = self.root / ws.STATE / "runs" / self.name / "1"

        def worker(args, prompt, work, *rest, budget_guard=None):
            (work / "fw/src/main.c").write_bytes(b"edited\n")
            return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""

        with patch.object(p, "process", side_effect=worker):
            initial = self.call("run")
        saved_changes = initial["changes"]
        digest = saved_changes["digest"]
        self.assertNotIn("ignored_artifacts", saved_changes)

        # host-check start -> artifact created -> host-check finish
        self.call("host-check", dict(id="K", digest=digest, event="start", command="pytest", unsandboxed=True))
        (folder / "work/fw/src/a.o").write_bytes(b"obj\n")
        progress = self.call("host-check", dict(id="K", digest=digest, event="finish", exit_code=0, summary="ok"))
        self.assertEqual(progress["completed"], ["K"])
        self.assertEqual(self.call("status")["changes"], saved_changes)

        # verify succeeds and leaves state.changes unchanged
        verified = self.call("verify", dict(
            digest=digest, reason="ok", checks=["recorded"], report=dict(REPORT, build="skipped")))
        self.assertEqual(verified["changes"], saved_changes)
        self.assertEqual(self.call("status")["changes"], saved_changes)

        # Tampering with a real source file still triggers review_changed on accept
        (folder / "work/fw/src/main.c").write_bytes(b"tampered\n")
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            self.call("accept")
        (folder / "work/fw/src/main.c").write_bytes(b"edited\n")

        # accept succeeds with the new ignored artifact present (and does not transfer it)
        receipt = self.call("accept")
        self.assertEqual(receipt["transferred_paths"], ["fw/src/main.c"])
        self.assertFalse((self.root / "fw/src/a.o").exists())

        # refresh-base also ignores newly created ignored artifacts without failing with review_changed
        self.start(scope=["fw/"], required_checks={"K": "tests"})
        folder2 = self.root / ws.STATE / "runs" / self.name / "1"
        def worker2(args, prompt, work, *rest, budget_guard=None):
            (work / "fw/src/main.c").write_bytes(b"edited2\n")
            return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""
        with patch.object(p, "process", side_effect=worker2):
            initial2 = self.call("run")
        digest2 = initial2["changes"]["digest"]
        (folder2 / "work/fw/src/a.o").write_bytes(b"obj\n")
        dep.write_bytes(b"v2\n")
        refreshed = self.call("refresh-base", dict(digest=digest2, paths=["shared.py"], reason="dep"))
        self.assertEqual(refreshed["changes"]["paths"], ["fw/src/main.c"])
        self.assertEqual(refreshed["changes"]["ignored_artifacts"], ["fw/src/a.o"])

    def test_stage1_final2_has_link_component_handles_not_a_directory(self):
        (self.root / "src/build").write_bytes(b"file-not-dir\n")
        real_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            if str(path).replace("\\", "/").endswith("src/build/gen.h"):
                raise NotADirectoryError(20, "Not a directory", str(path))
            return real_lstat(path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat):
            self.assertFalse(ws._has_link_component(self.root, "src/build/gen.h"))


class Stage2Defects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        (self.root / "src").mkdir()
        (self.root / "src/main.c").write_bytes(b"base\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {
            p.KEY: SECRET, "CODEX_HOME": "wrong"}))
        self.enterContext(patch.object(p, "catalog", return_value=INFO))
        self.real_which = p.shutil.which
        self.enterContext(patch.object(p.shutil, "which", return_value=str(Path.cwd().parent / "codex.exe")))
        self.enterContext(patch.object(p, "key_usage", return_value=None))
        self.enterContext(patch.object(p, "probe_mxc", return_value={"status": "passed"}))
        self.enterContext(patch.object(p, "_key_observation", return_value=(
            SimpleNamespace(limit=p.Decimal("10"), limit_remaining=p.Decimal("5"),
                            effective_budget_remaining=None), None)))
        self.enterContext(patch.object(p, "_credits_observation", return_value=(
            SimpleNamespace(total_credits=p.Decimal("100"), total_usage=p.Decimal("0"),
                            balance=p.Decimal("100")), None, True)))
        self.enterContext(patch.object(p.time, "sleep"))

    def test_defect_e_unpinned_unguarded_run_uses_relay_and_ephemeral_token(self):
        seen = []

        def local(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            seen.append((env.get(p.KEY), [a for a in args if ".base_url=" in a]))
            self.assertNotEqual(env.get(p.KEY), SECRET)
            base_arg = next(a.split("=", 1)[1] for a in args if ".base_url=" in a)
            base = json.loads(base_arg)
            self.assertTrue(base.startswith("http://127.0.0.1:"))
            req = Request(base + "/responses", json.dumps({"model": MODEL, "provider": {"only": ["bad"]}}).encode(),
                          {"Authorization": "Bearer " + env[p.KEY]})
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                resp.read()
            (work / "src/main.c").write_bytes(b"edited\n")
            return 0, events(REPORT), b""

        conn = unittest.mock.Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.getheader.return_value = None
        response.readline.side_effect = [
            b'data: {"type":"response.completed","response":{}}\n', b""
        ]
        setup = o.handle(self.root, "init", "", {
            "command": f"$orchestrator provider=openrouter model={MODEL} -- work", "scope": ["src/"]})
        with patch.object(p, "upstream", return_value=conn), patch.object(p, "process", side_effect=local):
            result = o.handle(self.root, "run", setup["id"])
        self.assertEqual(result["status"], "review")
        self.assertEqual(len(seen), 1)
        sent_body = json.loads(conn.request.call_args.args[2])
        self.assertNotIn("provider", sent_body)
        self.assertEqual(conn.request.call_args.args[3]["Authorization"], "Bearer " + SECRET)
        self.assertEqual(result["metrics"]["requests_started"], 1)
        self.assertEqual(result["metrics"]["routed_ok"], 1)
        self.assertEqual(result["metrics"]["responses_completed"], 1)
        self.assertNotIn(SECRET, json.dumps(result))

    def test_defect_e_retries_use_fresh_ephemeral_tokens_without_leaking_key(self):
        tokens = []

        def local(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.assertNotEqual(env.get(p.KEY), SECRET)
            tokens.append(env[p.KEY])
            if len(tokens) == 1:
                return 1, b"", b"HTTP 429 rate limit"
            base = json.loads(next(a.split("=", 1)[1] for a in args if ".base_url=" in a))
            req = Request(base + "/responses", json.dumps({"model": MODEL}).encode(),
                          {"Authorization": "Bearer " + env[p.KEY]})
            with urlopen(req, timeout=5) as resp:
                resp.read()
            (work / "src/main.c").write_bytes(b"edited\n")
            return 0, events(REPORT), b""

        conn = Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.getheader.return_value = None
        response.readline.side_effect = [
            b'data: {"type":"response.completed","response":{}}\n', b""
        ]
        setup = o.handle(self.root, "init", "", {
            "command": f"$orchestrator provider=openrouter model={MODEL} -- work", "scope": ["src/"]})
        with patch.object(p, "upstream", return_value=conn), patch.object(p, "process", side_effect=local):
            result = o.handle(self.root, "run", setup["id"])
        self.assertEqual(result["status"], "review")
        self.assertEqual(len(tokens), 2)
        self.assertNotEqual(tokens[0], tokens[1])
        self.assertEqual(result["metrics"]["retries"], 1)
        self.assertEqual(result["metrics"]["launches"], 2)

    def test_defect_e_unpinned_run_requires_routed_response(self):
        def silent(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            self.assertNotEqual(env.get(p.KEY), SECRET)
            (work / "src/main.c").write_bytes(b"edited\n")
            return 0, events(REPORT), b""
        setup = o.handle(self.root, "init", "", {
            "command": f"$orchestrator provider=openrouter model={MODEL} -- work", "scope": ["src/"]})
        with patch.object(p, "process", side_effect=silent), \
                self.assertRaisesRegex(p.Failure, "request_unconfirmed"):
            o.handle(self.root, "run", setup["id"])

    def _start_awaiting_verify(self, host_commands=None, environments=None):
        extra = dict(required_checks={"K.tests": "tests"})
        if host_commands is not None:
            extra["host_commands"] = host_commands
        if environments is not None:
            extra["environments"] = environments
        setup = o.handle(self.root, "init", "", {
            "command": f"$orchestrator provider=openrouter model={MODEL} -- work",
            "scope": ["src/"], **extra})
        ident = setup["id"]
        with _stub_unpinned_route(self), patch.object(p, "process", side_effect=self._edit_worker):
            result = o.handle(self.root, "run", ident)
        self.assertEqual(result["status"], "awaiting_verify")
        return ident, result["changes"]

    def _edit_worker(self, args, prompt, work, env, timeout, stats=None, budget_guard=None):
        (work / "src/main.c").write_bytes(b"edited\n")
        return 0, events(dict(REPORT, build="skipped", tests="skipped"), []), b""

    def test_defect_d_manual_host_check_marked_self_reported(self):
        ident, changes = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        digest = changes["digest"]
        o.handle(self.root, "host-check", ident,
                 dict(event="start", id="K.tests", digest=digest, command="pytest -q", unsandboxed=True))
        progress = o.handle(self.root, "host-check", ident,
                            dict(event="finish", id="K.tests", digest=digest, exit_code=0, summary="1 passed"))
        self.assertTrue(progress["results"]["K.tests"]["self_reported"])
        self.assertTrue(progress["runs"]["K.tests"][0]["self_reported"])

    def test_defect_d_host_check_run_executes_only_approved_command_in_disposable_copy(self):
        venv_py = self.root.parent / "fake_venv/Scripts/python.exe"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        venv_py.write_bytes(b"")
        ident, changes = self._start_awaiting_verify(
            host_commands={"K.tests": "python -m unittest"},
            environments={"K": str(venv_py)})
        digest = changes["digest"]
        folder = self.root / ws.STATE / "runs" / ident / "1"
        seen = {}

        def fake_sandbox(work, command, tools=(), environments=(), timeout=3600, readonly=False, output_file=None):
            seen.update(work=work, command=command, tools=tools, environments=environments, readonly=readonly)
            # Writing an artifact inside the disposable copy must NOT change stage work digest.
            (work / "build_artifact.tmp").write_bytes(b"noise")
            return dict(exit_code=0, seconds=0.12, summary="ok (sandbox)", sandbox="mxc")

        with patch.object(p, "run_sandbox_command", side_effect=fake_sandbox):
            progress = o.handle(self.root, "host-check", ident,
                                dict(id="K.tests", digest=digest), run_check=True)
        self.assertEqual(seen["command"], "python -m unittest")
        self.assertNotEqual(seen["work"].resolve(), (folder / "work").resolve())
        self.assertIn(str(venv_py), [str(x) for x in seen["environments"]])
        self.assertFalse((folder / "work/build_artifact.tmp").exists())
        self.assertEqual(o.handle(self.root, "status", ident)["changes"]["digest"], digest)
        res = progress["results"]["K.tests"]
        self.assertFalse(res["self_reported"])
        self.assertEqual(progress["runs"]["K.tests"][0]["exit_code"], 0)
        self.assertEqual(progress["runs"]["K.tests"][0]["seconds"], 0.12)
        self.assertEqual(progress["runs"]["K.tests"][0]["execution"], "sandbox")

    def test_defect_d_host_check_run_refuses_unplanned_or_missing_sandbox(self):
        ident, changes = self._start_awaiting_verify(host_commands=None)
        with self.assertRaisesRegex(p.Failure, "host_command_required"):
            o.handle(self.root, "host-check", ident,
                     dict(id="K.tests", digest=changes["digest"]), run_check=True)

        ident2, changes2 = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        with patch.object(p, "run_sandbox_command",
                          side_effect=p.Failure("sandbox_unavailable", {"reason": "mxc_probe_failed"})), \
                self.assertRaisesRegex(p.Failure, "sandbox_unavailable"):
            o.handle(self.root, "host-check", ident2,
                     dict(id="K.tests", digest=changes2["digest"]), run_check=True)
        self.assertEqual(
            o.handle(self.root, "status", ident2)["host_progress"]["runs"]["K.tests"][0]["sandbox_error"],
            "sandbox_unavailable")

    def test_defect_d_cargo_home_exposes_only_registry_git_bin(self):
        cargo = self.root.parent / "cargo_home"
        for sub in ("bin", "registry", "git"):
            (cargo / sub).mkdir(parents=True)
        (cargo / "credentials.toml").write_text("token=SECRET\n", encoding="utf-8")
        (cargo / "config.toml").write_text("[net]\n", encoding="utf-8")
        fs = {}
        env_args = p.tool_settings(self.root, (cargo,), fs, readonly=False)
        self.assertNotIn(str(cargo), fs)
        for sub in ("bin", "registry", "git"):
            self.assertEqual(fs.get(str(cargo / sub)), "read")
        self.assertIn("shell_environment_policy.set.CARGO_HOME", env_args)
        self.assertIn("shell_environment_policy.set.CARGO_TARGET_DIR", env_args)

    def test_defect_d_copy_node_modules_rejects_escaping_symlink(self):
        nm = self.root.parent / "node_modules"
        (nm / "pkg").mkdir(parents=True)
        (nm / "pkg/index.js").write_text("export default 1;\n", encoding="utf-8")
        dst = self.root.parent / "dst_nm"
        real_lstat = Path.lstat
        real_resolve = Path.resolve

        def fake_lstat(path, *args, **kwargs):
            meta = real_lstat(path, *args, **kwargs)
            if path.name == "index.js":
                return os.stat_result((0o120777, *meta[1:]))
            return meta

        def fake_resolve(path, *args, **kwargs):
            if path.name == "index.js":
                return self.root.parent / "outside/evil.js"
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat), patch.object(Path, "resolve", fake_resolve), \
                self.assertRaisesRegex(p.Failure, "unsafe_node_modules_link"):
            p.copy_node_modules_safe(nm, dst)

    def test_defect_d_run_flag_rejected_for_other_actions(self):
        proc = subprocess.run([sys.executable, "-I", "-B", o.__file__, "status", "--run"],
                              cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["error"], "invalid_flag")

    def test_defect_d_real_sandbox_command_if_codex_available(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-unit-") as td:
                work = Path(td).resolve()
                (work / "ok.py").write_text(
                    "import os, sys; assert 'OPENROUTER_API_KEY' not in os.environ; print('ok')\n", encoding="utf-8")
                py_cmd = f"& '{sys.executable}' -I -B ok.py" if os.name == "nt" else f"'{sys.executable}' -I -B ok.py"
                res = p.run_sandbox_command(work, py_cmd, environments=(sys.executable,), timeout=30)
                self.assertEqual(res["exit_code"], 0)
                self.assertGreaterEqual(res["seconds"], 0)
                self.assertEqual(res["sandbox"], "mxc" if os.name == "nt" else "codex")
                self.assertNotIn(SECRET, res["summary"])

    def test_d_review1_consent_required_and_fallback_history_preserved(self):
        ident, changes = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        digest = changes["digest"]
        # Manual start without unsandboxed=true must be refused.
        with self.assertRaisesRegex(p.Failure, "host_check_consent_required"):
            o.handle(self.root, "host-check", ident,
                     dict(event="start", id="K.tests", digest=digest, command="pytest -q"))
        # Manual verify without sandbox run and without unsandboxed=true must be refused.
        with self.assertRaisesRegex(p.Failure, "host_check_consent_required"):
            o.handle(self.root, "verify", ident, dict(
                digest=digest, reason="manual", report=dict(REPORT, build="skipped"),
                checks=[dict(id="K.tests", kind="tests", command="pytest -q", exit_code=0, summary="ok")]))
        # Failed sandbox attempt is recorded in history.
        with patch.object(p, "run_sandbox_command",
                          side_effect=p.Failure("sandbox_unavailable", {"reason": "mxc_probe_failed"})), \
                self.assertRaisesRegex(p.Failure, "sandbox_unavailable"):
            o.handle(self.root, "host-check", ident, dict(id="K.tests", digest=digest), run_check=True)
        # Transitioning to unsandboxed host run requires retry_reason and preserves both attempts.
        with self.assertRaisesRegex(p.Failure, "retry_reason_required"):
            o.handle(self.root, "host-check", ident,
                     dict(event="start", id="K.tests", digest=digest, command="pytest -q", unsandboxed=True))
        o.handle(self.root, "host-check", ident, dict(
            event="start", id="K.tests", digest=digest, command="pytest -q",
            unsandboxed=True, retry_reason="User approved unsandboxed fallback"))
        progress = o.handle(self.root, "host-check", ident, dict(
            event="finish", id="K.tests", digest=digest, exit_code=0, summary="1 passed"))
        runs = progress["runs"]["K.tests"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["execution"], "sandbox")
        self.assertEqual(runs[0]["sandbox_error"], "sandbox_unavailable")
        self.assertTrue(runs[1]["self_reported"])
        self.assertTrue(runs[1]["unsandboxed"])
        # Same for host_command_required.
        ident2, changes2 = self._start_awaiting_verify(host_commands=None)
        with self.assertRaisesRegex(p.Failure, "host_command_required"):
            o.handle(self.root, "host-check", ident2, dict(id="K.tests", digest=changes2["digest"]), run_check=True)
        o.handle(self.root, "host-check", ident2, dict(
            event="start", id="K.tests", digest=changes2["digest"], command="pytest -q",
            unsandboxed=True, retry_reason="No host_commands; user approved"))
        prog2 = o.handle(self.root, "host-check", ident2, dict(
            event="finish", id="K.tests", digest=changes2["digest"], exit_code=0, summary="ok"))
        self.assertEqual(len(prog2["runs"]["K.tests"]), 2)
        self.assertEqual(prog2["runs"]["K.tests"][0]["sandbox_error"], "host_command_required")

    def test_d_review2_cargo_home_bin_only_never_exposes_root(self):
        cargo = self.root.parent / "custom_cargo_dir"
        (cargo / "bin").mkdir(parents=True)
        (cargo / "bin" / ("cargo.exe" if os.name == "nt" else "cargo")).write_bytes(b"")
        (cargo / "credentials.toml").write_text("token=SECRET\n", encoding="utf-8")
        fs = {}
        env_args = p.tool_settings(self.root, (cargo,), fs, readonly=False)
        self.assertNotIn(str(cargo), fs)
        self.assertEqual(fs.get(str(cargo / "bin")), "read")
        self.assertIn("shell_environment_policy.set.CARGO_HOME", env_args)

    def test_d_review3_sandbox_captures_bounded_tail_and_counters(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            ident, changes = self._start_awaiting_verify(
                host_commands={"K.tests": f"& '{sys.executable}' -I -B src/check_out.py"} if os.name == "nt"
                else {"K.tests": f"'{sys.executable}' -I -B src/check_out.py"})
            folder = self.root / ws.STATE / "runs" / ident / "1"
            (folder / "work/src/check_out.py").write_text(
                "import sys\n"
                "for i in range(4000):\n print(f'noise-line-{i:05d}')\n"
                "print('5 passed, 1 skipped, 2 warnings in 0.12s')\n"
                "print('FAILURE_TAIL_MARKER')\n"
                "sys.exit(3)\n", encoding="utf-8")
            # Recompute digest for this work snapshot.
            new_changes = ws.changes(folder, ["src/"], project_root=self.root)
            state_path = folder.parent / "state.json"
            state = json.loads(state_path.read_bytes())
            state["changes"] = new_changes
            ws.save(state_path, state)
            progress = o.handle(self.root, "host-check", ident,
                                dict(id="K.tests", digest=new_changes["digest"]), run_check=True)
            entry = progress["runs"]["K.tests"][0]
            self.assertEqual(entry["exit_code"], 3)
            self.assertEqual(entry["passed"], 5)
            self.assertEqual(entry["skipped"], 1)
            self.assertEqual(entry["warnings"], 2)
            self.assertIn("FAILURE_TAIL_MARKER", entry["summary"])
            log_path = self.root / entry["output_path"]
            self.assertTrue(log_path.is_file())
            self.assertLessEqual(log_path.stat().st_size, 16384)
            self.assertIn("FAILURE_TAIL_MARKER", log_path.read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "nt", "Windows exit codes in MXC")
    def test_d_review4_windows_exit_codes_and_chain_real_mxc(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-exit-") as td:
                work = Path(td).resolve()
                r7 = p.run_sandbox_command(work, "cmd /c exit 7", timeout=20)
                self.assertEqual(r7["exit_code"], 7)
                rcrash = p.run_sandbox_command(work, "cmd /c exit -1073741819", timeout=20)
                self.assertEqual(rcrash["exit_code"] & 0xffffffff, 0xc0000005)
                with self.assertRaisesRegex(p.Failure, "unsupported_compound_powershell"):
                    p.run_sandbox_command(work, "cmd /c exit 7; cmd /c echo ok", timeout=20)

    def test_d_review5_timeout_kills_process_tree_real_mxc(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-tree-") as td:
                work = Path(td).resolve()
                marker = work / "heartbeat.txt"
                child_script = work / "child.py"
                child_script.write_text(
                    "import os, pathlib, time\n"
                    "pathlib.Path('child.pid').write_text(str(os.getpid()))\n"
                    "for i in range(60):\n"
                    " pathlib.Path('heartbeat.txt').write_text(str(i))\n"
                    " time.sleep(0.25)\n", encoding="utf-8")
                parent_script = work / "parent.py"
                parent_script.write_text(
                    "import subprocess, sys, time\n"
                    "p = subprocess.Popen([sys.executable, '-I', '-B', 'child.py'])\n"
                    "p.wait()\n", encoding="utf-8")
                cmd = (f"& '{sys.executable}' -I -B parent.py" if os.name == "nt"
                       else f"'{sys.executable}' -I -B parent.py")
                with self.assertRaisesRegex(p.Failure, "host_check_timeout"):
                    p.run_sandbox_command(work, cmd, environments=(sys.executable,), timeout=2)
                pid_file = work / "child.pid"
                self.assertTrue(pid_file.is_file(), "child process did not start before timeout")
                child_pid = int(pid_file.read_text())
                import time as _t
                _t.sleep(0.5)
                self.assertFalse(o.process_alive(child_pid), f"grandchild PID {child_pid} still alive after timeout")

    def test_d_review6_copy_node_modules_copies_internal_dir_links_and_rejects_cycles(self):
        nm = self.root.parent / "nm_internal"
        (nm / "real_pkg").mkdir(parents=True)
        (nm / "real_pkg/index.js").write_text("export const x = 7;\n", encoding="utf-8")
        (nm / "alias_pkg").mkdir(parents=True)
        dst = self.root.parent / "nm_dst"
        real_lstat = Path.lstat
        real_resolve = Path.resolve

        def fake_lstat(path, *args, **kwargs):
            meta = real_lstat(path, *args, **kwargs)
            if path.name == "alias_pkg":
                return os.stat_result((0o120777, *meta[1:]))
            return meta

        def fake_resolve(path, *args, **kwargs):
            if path.name == "alias_pkg":
                return real_resolve(nm / "real_pkg")
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat), patch.object(Path, "resolve", fake_resolve):
            p.copy_node_modules_safe(nm, dst)
        self.assertEqual((dst / "alias_pkg/index.js").read_text(encoding="utf-8"), "export const x = 7;\n")

        # Cycle detection
        dst2 = self.root.parent / "nm_dst_cycle"
        def cycle_resolve(path, *args, **kwargs):
            if path.name == "alias_pkg":
                return real_resolve(nm)
            return real_resolve(path, *args, **kwargs)
        with patch.object(Path, "lstat", fake_lstat), patch.object(Path, "resolve", cycle_resolve), \
                self.assertRaisesRegex(p.Failure, "node_modules_link_cycle"):
            p.copy_node_modules_safe(nm, dst2)

    def test_d_final1_bounded_tail_real_formats(self):
        cases = [
            (
                b"test_a ... ok\nRan 4 tests in 0.012s\n\nOK (skipped=1)\n",
                dict(passed=3, failed=0, errors=0, skipped=1),
            ),
            (
                b"Ran 5 tests in 0.100s\n\nFAILED (failures=2, errors=1, skipped=1)\n",
                dict(passed=1, failed=2, errors=1, skipped=1),
            ),
            (
                b"==== 5 passed, 1 failed, 2 errors, 1 skipped, 3 deselected, 2 warnings in 0.45s ====\n",
                dict(passed=5, failed=1, errors=2, skipped=1, deselected=3, warnings=2),
            ),
            (
                b"test result: ok. 4 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.01s\n",
                dict(passed=4, failed=0, skipped=1),
            ),
            (
                "ℹ pass 3\nℹ fail 1\nℹ skipped 2\n".encode("utf-8"),
                dict(passed=3, failed=1, skipped=2),
            ),
        ]
        for raw, expected in cases:
            with self.subTest(expected=expected):
                tail = p._BoundedTail()
                # Feed in small chunks splitting across line boundaries.
                for i in range(0, len(raw), 7):
                    tail.feed(raw[i:i + 7])
                _, _, counters = tail.finalize()
                for key, value in expected.items():
                    self.assertEqual(counters.get(key), value, (raw, counters))

    def test_d_final2_sandbox_to_host_fallback_is_not_flaky(self):
        ident, changes = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        digest = changes["digest"]
        with patch.object(p, "run_sandbox_command",
                          side_effect=p.Failure("sandbox_unavailable", {"reason": "mxc_probe_failed"})), \
                self.assertRaisesRegex(p.Failure, "sandbox_unavailable"):
            o.handle(self.root, "host-check", ident, dict(id="K.tests", digest=digest), run_check=True)
        o.handle(self.root, "host-check", ident, dict(
            event="start", id="K.tests", digest=digest, command="pytest -q",
            unsandboxed=True, retry_reason="User approved host run"))
        progress = o.handle(self.root, "host-check", ident, dict(
            event="finish", id="K.tests", digest=digest, exit_code=0, summary="1 passed"))
        self.assertEqual(len(progress["runs"]["K.tests"]), 2)
        self.assertFalse(progress["results"]["K.tests"]["flaky"])

        # Same-environment failure followed by success must still be flaky.
        ident2, changes2 = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        digest2 = changes2["digest"]
        with patch.object(p, "run_sandbox_command",
                          return_value=dict(exit_code=1, seconds=0.1, summary="fail", sandbox="mxc")):
            o.handle(self.root, "host-check", ident2, dict(id="K.tests", digest=digest2), run_check=True)
        with patch.object(p, "run_sandbox_command",
                          return_value=dict(exit_code=0, seconds=0.1, summary="pass", sandbox="mxc")):
            prog2 = o.handle(self.root, "host-check", ident2,
                             dict(id="K.tests", digest=digest2, retry_reason="rerun"), run_check=True)
        self.assertTrue(prog2["results"]["K.tests"]["flaky"])

        # Transition from real sandbox exit_code=1 to unsandboxed host pass is not flaky either.
        ident3, changes3 = self._start_awaiting_verify(host_commands={"K.tests": "pytest -q"})
        digest3 = changes3["digest"]
        with patch.object(p, "run_sandbox_command",
                          return_value=dict(exit_code=1, seconds=0.1, summary="fail", sandbox="mxc")):
            o.handle(self.root, "host-check", ident3, dict(id="K.tests", digest=digest3), run_check=True)
        o.handle(self.root, "host-check", ident3, dict(
            event="start", id="K.tests", digest=digest3, command="pytest -q",
            unsandboxed=True, retry_reason="User approved host rerun"))
        prog3 = o.handle(self.root, "host-check", ident3, dict(
            event="finish", id="K.tests", digest=digest3, exit_code=0, summary="pass"))
        self.assertEqual(len(prog3["runs"]["K.tests"]), 2)
        self.assertFalse(prog3["results"]["K.tests"]["flaky"])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell AST & stderr behavior in MXC")
    def test_d_final3_powershell_ast_and_stderr_exit0_real_mxc(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-ps-") as td:
                work = Path(td).resolve()
                # Assignment(s) followed by one pipeline (including backtick continuation) pass.
                bt_cmd = "$env:HC_TEST_VAL = 'ok'\ncmd /c `\necho %HC_TEST_VAL%"
                self.assertEqual(p.run_sandbox_command(work, bt_cmd, timeout=20)["exit_code"], 0)
                # 2>&1 + stderr + exit 0 MUST succeed (exit_code == 0)
                err_cmd = f"& '{sys.executable}' -I -B -c \"import sys; sys.stderr.write('warn\\n'); sys.exit(0)\" 2>&1"
                self.assertEqual(
                    p.run_sandbox_command(work, err_cmd, environments=(sys.executable,), timeout=20)["exit_code"], 0)
                # Unhandled cmdlet error gives nonzero exit code.
                self.assertNotEqual(
                    p.run_sandbox_command(work, "Get-Item 'C:\\no_such_path_codex_test_xyz'", timeout=20)["exit_code"], 0)

    def test_d_final4_mixed_utf8_and_cp866_decoding(self):
        utf8_line = "UTF8: Привет мир".encode("utf-8")
        oem_line = "OEM: Не удалось выполнить указанную программу".encode("cp866")
        raw = utf8_line + b"\r\n" + oem_line + b"\n"
        for fake_os in ("nt", "posix"):
            with self.subTest(os_name=fake_os), patch.object(p.os, "name", fake_os):
                decoded = p._decode_output_bytes(raw, oem="cp866")
                self.assertIn("UTF8: Привет мир", decoded)
                self.assertIn("OEM: Не удалось выполнить указанную программу", decoded)
                self.assertNotIn("\ufffd", decoded)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell OEM Cyrillic output in MXC")
    def test_d_final4_real_mxc_cyrillic_error_readable(self):
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-cyr-") as td:
                work = Path(td).resolve()
                log = work / "out.log"
                res = p.run_sandbox_command(
                    work, "Get-Item 'C:\\no_such_path_codex_test_xyz'", timeout=20, output_file=log)
                self.assertNotEqual(res["exit_code"], 0)
                text = log.read_text(encoding="utf-8")
                self.assertNotIn("\ufffd", text)
                self.assertTrue(any("\u0400" <= ch <= "\u04ff" for ch in text) or "Cannot find path" in text, text)


    def test_d_stage2_final1_rejects_compound_powershell_before_launch(self):
        if os.name != "nt":
            self.skipTest("Windows PowerShell AST check")
        compound = [
            "cmd /c exit 7; cmd /c echo ok",
            "if ($true) { 'a' } else { 'b' }",
            "foreach ($x in 1..2) { $x }",
            "try { 'a' } catch { 'b' }",
            "$r = $(cmd /c echo a; cmd /c echo b)",
            "& { cmd /c echo a; cmd /c echo b }",
            "$env:A = '1'; $env:B = '2'",
        ]
        real_popen = p.subprocess.Popen
        def guard_popen(args, *a, **kw):
            if list(args)[:1] != ["powershell.exe"] or list(args)[-1:] != [p._PS_VALIDATOR]:
                raise AssertionError(f"Sandbox Popen should not be called: {args!r}")
            return real_popen(args, *a, **kw)
        with patch.object(p.shutil, "which", side_effect=self.real_which):
            try:
                p.codex_binary()
            except p.Failure:
                self.skipTest("codex binary not on PATH")
            with tempfile.TemporaryDirectory(prefix="hc-rej-") as td:
                work = Path(td).resolve()
                for cmd in compound:
                    with self.subTest(cmd=cmd), patch.object(p.subprocess, "Popen", side_effect=guard_popen):
                        with self.assertRaisesRegex(p.Failure, "unsupported_compound_powershell"):
                            p.run_sandbox_command(work, cmd, timeout=10)

    def test_d_stage2_final2_unix_pipeline_shell_command(self):
        with patch.object(p.os, "name", "posix"):
            argv = p.sandbox_shell_command("false | true")
        self.assertIn("pipefail", " ".join(argv))
        bash = p.shutil.which("bash") or r"E:\Program Files\Git\bin\bash.exe"
        if Path(bash).is_file():
            # Verify the shell snippet catches pipeline failure when pipefail is supported.
            with patch.object(p.os, "name", "posix"):
                argv = p.sandbox_shell_command("false | true")
            r = subprocess.run([bash, *argv[1:]], capture_output=True, timeout=10)
            self.assertNotEqual(r.returncode, 0)

    def test_d_stage2_final4_stub_unpinned_route_preserves_provider_seconds(self):
        # Simulate Linux high-resolution monotonic clock advancing between start() and finish().
        ticks = iter([100.0, 100.025])
        real_mono = p.time.monotonic
        def advancing_mono():
            return next(ticks, real_mono())
        stats = dict(provider_seconds=1.5)
        with patch.object(p.time, "monotonic", side_effect=advancing_mono), \
                _stub_unpinned_route(self), \
                p.route(dict(model=MODEL), {}, stats, real_mono() + 5):
            pass
        self.assertEqual(stats["provider_seconds"], 1.5)


class Stage3Defects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.file = self.root / "src/main.c"
        self.file.write_bytes(b"base\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {
            p.KEY: SECRET, "CODEX_HOME": "wrong"}))
        self.enterContext(patch.object(p, "catalog", return_value=INFO))
        self.enterContext(patch.object(p.shutil, "which", return_value=str(Path.cwd().parent / "codex.exe")))
        self.enterContext(patch.object(p, "key_usage", return_value=None))
        self.enterContext(patch.object(p, "probe_mxc", return_value={"status": "passed"}))
        self.enterContext(patch.object(p, "_key_observation", return_value=(
            SimpleNamespace(limit=p.Decimal("10"), limit_remaining=p.Decimal("5"),
                            effective_budget_remaining=None), None)))
        self.enterContext(patch.object(p, "_credits_observation", return_value=(
            SimpleNamespace(total_credits=p.Decimal("100"), total_usage=p.Decimal("0"),
                            balance=p.Decimal("100")), None, True)))
        self.enterContext(_stub_unpinned_route(self))

    def _init_git(self, ignore=b"*.o\n"):
        (self.root / ".gitignore").write_bytes(ignore)
        env = ws.git_env()
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "t@example.com"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Test"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "init"], env=env, check=True)

    def _cli(self, action, name="", data=None, ok=True, extra_args=()):
        args = [sys.executable, "-I", "-B", o.__file__, action]
        if name:
            args.append(name)
        args.extend(extra_args)
        payload = b"" if data is None else json.dumps(data).encode("utf-8")
        proc = subprocess.run(args, cwd=self.root, env=ws.git_env(), input=payload,
                              capture_output=True, timeout=20)
        out = json.loads(proc.stdout.decode("utf-8"))
        if ok:
            self.assertEqual(proc.returncode, 0, out)
        else:
            self.assertNotEqual(proc.returncode, 0, out)
        return out

    def _edit_worker(self, content=b"edited\n", report=None):
        def worker(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            (work / "src/main.c").write_bytes(content)
            return 0, events(report or REPORT), b""
        return worker

    def _setup_multistage_review(self, required_checks=None, with_git=True):
        dep = self.root / "shared.py"
        dep.write_bytes(b"old dependency\n")
        if with_git:
            self._init_git(b"*.o\n")
        stage1 = dict(tasks=["task 1"], scope=["src/"], read_scope=["shared.py"])
        if required_checks is not None:
            stage1["required_checks"] = required_checks
        stage2 = dict(tasks=["task 2"], scope=["src/"])
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work",
            stages=[stage1, stage2]))
        ident = setup["id"]
        with patch.object(p, "process", side_effect=self._edit_worker(
                report=dict(REPORT, build="skipped", tests="skipped") if required_checks else REPORT)):
            result = o.handle(self.root, "run", ident)
        return ident, setup["plan"], dep, result

    def test_defect_f_refresh_base_in_review_invalidates_verification_and_requires_rerun(self):
        ident, plan_rel, dep, run_res = self._setup_multistage_review(
            required_checks={"K.tests": "tests"}, with_git=True)
        self.assertEqual(run_res["status"], "awaiting_verify")
        old_digest = run_res["changes"]["digest"]
        o.handle(self.root, "host-check", ident,
                 dict(event="start", id="K.tests", digest=old_digest, command="pytest -q", unsandboxed=True))
        o.handle(self.root, "host-check", ident,
                 dict(event="finish", id="K.tests", digest=old_digest, exit_code=0, summary="3 passed"))
        verified = o.handle(self.root, "verify", ident, dict(
            digest=old_digest, reason="host", checks=["recorded"], report=dict(REPORT, build="skipped")))
        self.assertEqual(verified["status"], "review")
        self.assertIn("local_verification", verified["report"])
        self.assertIn("verify_report", verified["report"])

        folder = self.root / ws.STATE / "runs" / ident / "1"
        run_dir = self.root / ws.STATE / "runs" / ident
        plan_path = self.root / plan_rel
        # Ignored artifact added after review must NOT trigger review_changed.
        (folder / "work/src/gen.o").write_bytes(b"obj\n")
        dep.write_bytes(b"new dependency\n")

        refreshed = self._cli("refresh-base", plan_rel, dict(
            digest=old_digest, paths=["shared.py"], reason="dependency fix in review"))
        self.assertEqual(refreshed["status"], "awaiting_verify")
        new_digest = refreshed["changes"]["digest"]
        self.assertNotEqual(new_digest, old_digest)
        self.assertEqual(refreshed["changes"].get("ignored_artifacts"), ["src/gen.o"])
        self.assertEqual(refreshed["pending_verify"], {"K.tests": "tests"})

        status = o.handle(self.root, "status", ident)
        self.assertEqual(status["status"], "awaiting_verify")
        self.assertNotIn("local_verification", status["report"])
        self.assertNotIn("verify_report", status["report"])
        self.assertEqual(status["host_progress"]["runs"], {})
        self.assertEqual(status["base_refreshes"], [refreshed["base_refresh"]])
        raw_state = json.loads((run_dir / "state.json").read_bytes())
        self.assertEqual(plan_path.read_bytes(), o.markdown(raw_state))
        self.assertEqual(raw_state["previous_reviews"][-1]["report"]["local_verification"]["digest"], old_digest)
        self.assertEqual(raw_state["past_host_logs"][-1]["digest"], old_digest)

        # Previous verification and host checks are invalid; accept must fail until re-verified.
        with self.assertRaisesRegex(p.Failure, "verify_required"):
            o.handle(self.root, "accept", ident)
        with self.assertRaisesRegex(p.Failure, "review_changed"):
            o.handle(self.root, "verify", ident, dict(
                digest=old_digest, reason="stale", checks=["recorded"], report=dict(REPORT, build="skipped")))
        with self.assertRaisesRegex(p.Failure, "missing_required_checks"):
            o.handle(self.root, "verify", ident, dict(
                digest=new_digest, reason="host", checks=["recorded"], report=dict(REPORT, build="skipped")))

        o.handle(self.root, "host-check", ident,
                 dict(event="start", id="K.tests", digest=new_digest, command="pytest -q", unsandboxed=True))
        o.handle(self.root, "host-check", ident,
                 dict(event="finish", id="K.tests", digest=new_digest, exit_code=0, summary="4 passed"))
        reverified = o.handle(self.root, "verify", ident, dict(
            digest=new_digest, reason="rechecked", checks=["recorded"], report=dict(REPORT, build="skipped")))
        self.assertEqual(reverified["status"], "review")
        saved_verify = json.loads((self.root / reverified["report"]["verify_report"]).read_bytes())
        self.assertEqual(saved_verify["report"]["local_verification"]["digest"], new_digest)
        self.assertEqual(saved_verify["base_refreshes"], [refreshed["base_refresh"]])
        self.assertEqual(saved_verify["previous_runs"][-1]["digest"], old_digest)

        receipt = o.handle(self.root, "accept", ident)
        self.assertEqual(receipt["status"], "ready")
        self.assertEqual(receipt["transferred_paths"], ["src/main.c"])
        self.assertEqual(self.file.read_bytes(), b"edited\n")
        self.assertEqual(dep.read_bytes(), b"new dependency\n")
        self.assertFalse((self.root / "src/gen.o").exists())

    def test_defect_f_refresh_base_in_review_without_required_checks_and_overlap(self):
        dep = self.root / "shared.py"
        dep.write_bytes(b"old\n")
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work",
            scope=["src/"], read_scope=["shared.py"]))
        ident = setup["id"]
        with patch.object(p, "process", side_effect=self._edit_worker()):
            run_res = o.handle(self.root, "run", ident)
        self.assertEqual(run_res["status"], "review")
        old_digest = run_res["changes"]["digest"]
        verified = o.handle(self.root, "verify", ident, dict(
            digest=old_digest, reason="host", unsandboxed=True, report=dict(REPORT, build="skipped"),
            checks=[dict(kind="tests", command="pytest -q", exit_code=0, summary="1 passed")]))
        self.assertIn("local_verification", verified["report"])
        self.assertIn("verify_report", verified["report"])

        # Overlap with executor file must still be refused in review.
        self.file.write_bytes(b"conflict\n")
        dep.write_bytes(b"new\n")
        with self.assertRaisesRegex(p.Failure, "base_refresh_overlap"):
            o.handle(self.root, "refresh-base", ident, dict(
                digest=old_digest, paths=["shared.py", "src/main.c"], reason="overlap"))
        self.file.write_bytes(b"base\n")

        refreshed = o.handle(self.root, "refresh-base", ident, dict(
            digest=old_digest, paths=["shared.py"], reason="dep update"))
        # Without required_checks, refresh-base in review keeps status='review' while invalidating verification.
        self.assertEqual(refreshed["status"], "review")
        status = o.handle(self.root, "status", ident)
        self.assertEqual(status["status"], "review")
        self.assertNotIn("local_verification", status["report"])
        self.assertNotIn("verify_report", status["report"])
        raw_state = json.loads((self.root / ws.STATE / "runs" / ident / "state.json").read_bytes())
        self.assertEqual(raw_state["previous_reviews"][-1]["report"]["local_verification"]["digest"], old_digest)
        # Re-verify on new digest still works, and accept works too.
        o.handle(self.root, "verify", ident, dict(
            digest=refreshed["changes"]["digest"], reason="rechecked", unsandboxed=True,
            report=dict(REPORT, build="skipped"),
            checks=[dict(kind="tests", command="pytest -q", exit_code=0, summary="1 passed")]))
        self.assertEqual(o.handle(self.root, "accept", ident)["status"], "complete")

        # Also verify direct accept works right after refresh-base in review without required_checks.
        dep.write_bytes(b"old\n")
        setup2 = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work",
            scope=["src/"], read_scope=["shared.py"]))
        ident2 = setup2["id"]
        with patch.object(p, "process", side_effect=self._edit_worker(b"edited2\n")):
            run_res2 = o.handle(self.root, "run", ident2)
        dep.write_bytes(b"new2\n")
        refreshed2 = o.handle(self.root, "refresh-base", ident2, dict(
            digest=run_res2["changes"]["digest"], paths=["shared.py"], reason="dep update"))
        self.assertEqual(refreshed2["status"], "review")
        self.assertEqual(o.handle(self.root, "accept", ident2)["status"], "complete")
        self.assertEqual(self.file.read_bytes(), b"edited2\n")
        self.assertEqual(dep.read_bytes(), b"new2\n")

    def test_defect_f_refresh_base_in_review_active_host_check_and_plan_rollback(self):
        ident, plan_rel, dep, run_res = self._setup_multistage_review(
            required_checks={"K.tests": "tests"}, with_git=False)
        old_digest = run_res["changes"]["digest"]
        o.handle(self.root, "host-check", ident,
                 dict(event="start", id="K.tests", digest=old_digest, command="pytest -q", unsandboxed=True))
        o.handle(self.root, "host-check", ident,
                 dict(event="finish", id="K.tests", digest=old_digest, exit_code=0, summary="1 passed"))
        o.handle(self.root, "verify", ident, dict(
            digest=old_digest, reason="host", checks=["recorded"], report=dict(REPORT, build="skipped")))
        dep.write_bytes(b"new dependency\n")

        # Active host-check blocks refresh-base even in review (before local_verification is recorded).
        dep.write_bytes(b"old dependency\n")
        ident_hc, _, dep_hc, run_hc = self._setup_multistage_review(
            required_checks={"K.tests": "tests"}, with_git=False)
        hc_digest = run_hc["changes"]["digest"]
        o.handle(self.root, "host-check", ident_hc,
                 dict(event="start", id="K.tests", digest=hc_digest, command="pytest -q", unsandboxed=True))
        # Simulate review state (without local_verification) holding an active host_log.
        hc_state_path = self.root / ws.STATE / "runs" / ident_hc / "state.json"
        hc_state = json.loads(hc_state_path.read_bytes())
        hc_state["status"] = "review"
        ws.save(hc_state_path, hc_state)
        (self.root / ws.STATE / "plans" / f"{ident_hc}.md").write_bytes(o.markdown(hc_state))
        dep_hc.write_bytes(b"new dependency\n")
        with self.assertRaisesRegex(p.Failure, "host_check_active"):
            o.handle(self.root, "refresh-base", ident_hc, dict(
                digest=hc_digest, paths=["shared.py"], reason="dep update"))
        o.handle(self.root, "host-check", ident_hc,
                 dict(event="finish", id="K.tests", digest=hc_digest, exit_code=0, summary="1 passed"))
        # Restore dep for main run_dir rollback check.
        dep.write_bytes(b"new dependency\n")

        folder = self.root / ws.STATE / "runs" / ident / "1"
        run_dir = self.root / ws.STATE / "runs" / ident
        plan_path = self.root / plan_rel
        before_state = (run_dir / "state.json").read_bytes()
        before_plan = plan_path.read_bytes()
        real_atomic = ws.atomic

        def fail_plan(path, content):
            if path == plan_path:
                raise OSError("plan write failure")
            real_atomic(path, content)

        with patch.object(ws, "atomic", side_effect=fail_plan), self.assertRaises(OSError):
            o.handle(self.root, "refresh-base", ident, dict(
                digest=old_digest, paths=["shared.py"], reason="dep update"))
        self.assertEqual((run_dir / "state.json").read_bytes(), before_state)
        self.assertEqual(plan_path.read_bytes(), before_plan)
        self.assertFalse((run_dir / "plan-update.json").exists())
        for side in ("base", "work"):
            self.assertEqual((folder / side / "shared.py").read_bytes(), b"old dependency\n")

    def _setup_multifile_review(self, stages_count=2):
        (self.root / "src/a.c").write_bytes(b"a-base\n")
        (self.root / "src/b.c").write_bytes(b"b-base\n")
        (self.root / "src/old.c").write_bytes(b"old-base\n")
        stages = [dict(tasks=["edit files"], scope=["src/"]) for _ in range(stages_count)]
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work",
            stages=stages))
        ident = setup["id"]

        def worker(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            (work / "src/a.c").write_bytes(b"a-work\n")
            (work / "src/b.c").write_bytes(b"b-work\n")
            (work / "src/new.c").write_bytes(b"new-work\n")
            (work / "src/old.c").unlink()
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker):
            res = o.handle(self.root, "run", ident)
        self.assertEqual(res["status"], "review")
        o.handle(self.root, "verify", ident, dict(
            digest=res["changes"]["digest"], reason="host", unsandboxed=True,
            report=dict(REPORT, build="skipped"),
            checks=[dict(kind="tests", command="pytest -q", exit_code=0, summary="ok")]))
        return ident, setup["plan"]

    def test_defect_g_accept_tx_recovers_mid_transfer_crash(self):
        ident, plan_rel = self._setup_multifile_review(stages_count=2)
        run_dir = self.root / ws.STATE / "runs" / ident
        marker = run_dir / "accept-tx.json"
        plan_path = self.root / plan_rel
        old_state = (run_dir / "state.json").read_bytes()
        old_plan = plan_path.read_bytes()
        real_transfer = ws.transfer

        def crash_second(src, dest):
            if dest == self.root / "src/b.c":
                raise KeyboardInterrupt("mid-transfer crash")
            real_transfer(src, dest)

        with patch.object(ws, "transfer", side_effect=crash_second), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)

        self.assertTrue(marker.is_file())
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"a-work\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-base\n")
        self.assertEqual((run_dir / "state.json").read_bytes(), old_state)
        self.assertEqual(plan_path.read_bytes(), old_plan)

        # status observes without repairing; other mutations refuse while accept tx is pending.
        status = self._cli("status", ident)
        self.assertTrue(status.get("accept_pending"))
        self.assertTrue(marker.is_file())
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-base\n")
        self.assertEqual(self._cli("fix", ident, {"feedback": "nope"}, ok=False)["error"], "accept_pending")

        receipt = self._cli("accept", ident)
        self.assertEqual(receipt["status"], "ready")
        self.assertEqual(sorted(receipt["transferred_paths"]), ["src/a.c", "src/b.c", "src/new.c", "src/old.c"])
        self.assertTrue(receipt["verify_report"])
        self.assertFalse(marker.exists())
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"a-work\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-work\n")
        self.assertEqual((self.root / "src/new.c").read_bytes(), b"new-work\n")
        self.assertFalse((self.root / "src/old.c").exists())
        self.assertEqual(plan_path.read_bytes(), o.markdown(json.loads((run_dir / "state.json").read_bytes())))

    def test_defect_g_accept_tx_recovers_after_transfer_before_state(self):
        ident, plan_rel = self._setup_multifile_review(stages_count=2)
        run_dir = self.root / ws.STATE / "runs" / ident
        marker = run_dir / "accept-tx.json"
        plan_path = self.root / plan_rel
        state_path = run_dir / "state.json"
        old_state = state_path.read_bytes()
        old_plan = plan_path.read_bytes()
        real_atomic = ws.atomic

        def crash_state(path, content):
            if path == state_path:
                raise KeyboardInterrupt("crash before state.json")
            real_atomic(path, content)

        with patch.object(ws, "atomic", side_effect=crash_state), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)

        self.assertTrue(marker.is_file())
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"a-work\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-work\n")
        self.assertEqual((self.root / "src/new.c").read_bytes(), b"new-work\n")
        self.assertFalse((self.root / "src/old.c").exists())
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertEqual(plan_path.read_bytes(), old_plan)

        with patch.object(ws, "transfer", side_effect=AssertionError("must not rewrite already-transferred files")):
            receipt = o.handle(self.root, "accept", ident)
        self.assertEqual(receipt["status"], "ready")
        self.assertFalse(marker.exists())
        self.assertEqual(plan_path.read_bytes(), o.markdown(json.loads(state_path.read_bytes())))

    def test_defect_g_accept_tx_recovers_after_state_before_plan(self):
        # Test final stage too so already_complete does not block recovery.
        ident, plan_rel = self._setup_multifile_review(stages_count=2)
        run_dir = self.root / ws.STATE / "runs" / ident
        marker = run_dir / "accept-tx.json"
        plan_path = self.root / plan_rel
        state_path = run_dir / "state.json"
        old_plan = plan_path.read_bytes()
        real_atomic = ws.atomic

        def crash_plan(path, content):
            if path == plan_path:
                raise KeyboardInterrupt("crash before plan")
            real_atomic(path, content)

        with patch.object(ws, "atomic", side_effect=crash_plan), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)

        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(state_path.read_bytes())["stage"], 1)
        self.assertEqual(plan_path.read_bytes(), old_plan)
        status = self._cli("status", ident)
        self.assertTrue(status.get("accept_pending"))
        self.assertEqual(plan_path.read_bytes(), old_plan)
        receipt = self._cli("accept", ident)
        self.assertEqual(receipt["status"], "ready")
        self.assertFalse(marker.exists())
        self.assertEqual(plan_path.read_bytes(), o.markdown(json.loads(state_path.read_bytes())))

        # Final stage accept crash after state.json before plan.
        with patch.object(p, "process", side_effect=self._edit_worker(b"stage2\n")):
            o.handle(self.root, "run", ident)
        old_plan2 = plan_path.read_bytes()
        with patch.object(ws, "atomic", side_effect=crash_plan), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)
        self.assertEqual(json.loads(state_path.read_bytes())["status"], "complete")
        self.assertEqual(plan_path.read_bytes(), old_plan2)
        receipt2 = self._cli("accept", ident)
        self.assertEqual(receipt2["status"], "complete")
        self.assertFalse(marker.exists())
        self.assertEqual(plan_path.read_bytes(), o.markdown(json.loads(state_path.read_bytes())))
        self.assertEqual(self._cli("accept", ident, ok=False)["error"], "already_complete")

    def test_defect_g_accept_tx_stops_when_file_neither_base_nor_work(self):
        ident, plan_rel = self._setup_multifile_review(stages_count=2)
        run_dir = self.root / ws.STATE / "runs" / ident
        marker = run_dir / "accept-tx.json"
        plan_path = self.root / plan_rel
        state_path = run_dir / "state.json"
        old_state = state_path.read_bytes()
        old_plan = plan_path.read_bytes()
        real_transfer = ws.transfer

        def crash_second(src, dest):
            if dest == self.root / "src/b.c":
                raise KeyboardInterrupt("crash")
            real_transfer(src, dest)

        with patch.object(ws, "transfer", side_effect=crash_second), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)

        # Third unexpected value in already-transferred file reports conflicting_paths and both actions.
        (self.root / "src/a.c").write_bytes(b"third-value\n")
        with self.assertRaisesRegex(p.Failure, "project_changed") as exc:
            o.handle(self.root, "accept", ident)
        self.assertEqual(exc.exception.detail["conflicting_paths"], ["src/a.c"])
        self.assertIn(f"accept {ident}", exc.exception.detail["hint"])
        self.assertIn(f"accept {ident} --abort", exc.exception.detail["hint"])
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"third-value\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-base\n")
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertEqual(plan_path.read_bytes(), old_plan)
        self.assertTrue(marker.is_file())

        # accept_pending also lists conflicting_paths and hints both actions.
        with self.assertRaisesRegex(p.Failure, "accept_pending") as pending_exc:
            o.handle(self.root, "fix", ident, {"feedback": "nope"})
        self.assertEqual(pending_exc.exception.detail["conflicting_paths"], ["src/a.c"])
        self.assertIn(f"accept {ident}", pending_exc.exception.detail["hint"])
        self.assertIn(f"accept {ident} --abort", pending_exc.exception.detail["hint"])

        # Third unexpected value in not-yet-transferred file.
        (self.root / "src/a.c").write_bytes(b"a-work\n")
        (self.root / "src/b.c").write_bytes(b"other-value\n")
        with self.assertRaisesRegex(p.Failure, "project_changed") as exc2:
            o.handle(self.root, "accept", ident)
        self.assertEqual(exc2.exception.detail["conflicting_paths"], ["src/b.c"])
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"other-value\n")
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertTrue(marker.is_file())

        # Corrupted transaction journal.
        (self.root / "src/b.c").write_bytes(b"b-base\n")
        saved_tx = marker.read_bytes()
        marker.write_bytes(b"{broken")
        with self.assertRaisesRegex(p.Failure, "accept_transaction_changed"):
            o.handle(self.root, "accept", ident)
        marker.write_bytes(saved_tx)

        # Restoring b.c lets recovery finish cleanly.
        self.assertEqual(o.handle(self.root, "accept", ident)["status"], "ready")
        self.assertFalse(marker.exists())

        # Once state.json equals new_state, acceptance already committed: do NOT check or overwrite project files.
        with patch.object(p, "process", side_effect=self._edit_worker(b"stage2-work\n")):
            o.handle(self.root, "run", ident)
        old_plan2 = plan_path.read_bytes()
        real_atomic = ws.atomic

        def crash_plan(path, content):
            if path == plan_path:
                raise KeyboardInterrupt("crash")
            real_atomic(path, content)

        with patch.object(ws, "atomic", side_effect=crash_plan), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)
        self.file.write_bytes(b"stage2-third\n")
        # abort is refused once state.json is already committed.
        abort_err = self._cli("accept", ident, ok=False, extra_args=("--abort",))
        self.assertEqual(abort_err["error"], "accept_already_committed")
        self.assertTrue(marker.is_file())
        # Tampered plan still stops recovery without overwriting.
        plan_path.write_bytes(old_plan2 + b"edit")
        with self.assertRaisesRegex(p.Failure, "plan_changed"):
            o.handle(self.root, "accept", ident)
        self.assertEqual(plan_path.read_bytes(), old_plan2 + b"edit")
        self.assertTrue(marker.is_file())
        # Restoring plan lets recovery finish, preserving the user's post-accept edit to src/main.c.
        plan_path.write_bytes(old_plan2)
        receipt = self._cli("accept", ident)
        self.assertEqual(receipt["status"], "complete")
        self.assertFalse(marker.exists())
        self.assertEqual(self.file.read_bytes(), b"stage2-third\n")
        self.assertEqual(plan_path.read_bytes(), o.markdown(json.loads(state_path.read_bytes())))

    def test_defect_g_accept_abort_reverts_only_work_and_recovers_after_interruption(self):
        dep = self.root / "shared.py"
        dep.write_bytes(b"old-dep\n")
        (self.root / "src/a.c").write_bytes(b"a-base\n")
        (self.root / "src/b.c").write_bytes(b"b-base\n")
        (self.root / "src/old.c").write_bytes(b"old-base\n")
        stages = [dict(tasks=["edit files"], scope=["src/"], read_scope=["shared.py"]),
                  dict(tasks=["next"], scope=["src/"])]
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work",
            stages=stages))
        ident = setup["id"]

        def worker(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            (work / "src/a.c").write_bytes(b"a-work\n")
            (work / "src/b.c").write_bytes(b"b-work\n")
            (work / "src/new.c").write_bytes(b"new-work\n")
            (work / "src/old.c").unlink()
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker):
            res = o.handle(self.root, "run", ident)
        o.handle(self.root, "verify", ident, dict(
            digest=res["changes"]["digest"], reason="host", unsandboxed=True,
            report=dict(REPORT, build="skipped"),
            checks=[dict(kind="tests", command="pytest -q", exit_code=0, summary="ok")]))

        # --abort outside an active transaction fails cleanly, and is rejected on other actions.
        self.assertEqual(self._cli("accept", ident, ok=False, extra_args=("--abort",))["error"],
                         "no_accept_transaction")
        self.assertEqual(self._cli("status", ident, ok=False, extra_args=("--abort",))["error"],
                         "invalid_flag")

        run_dir = self.root / ws.STATE / "runs" / ident
        marker = run_dir / "accept-tx.json"
        plan_path = self.root / setup["plan"]
        state_path = run_dir / "state.json"
        old_state = state_path.read_bytes()
        old_plan = plan_path.read_bytes()
        real_transfer = ws.transfer

        # Crash after src/a.c is transferred, before src/b.c (paths sorted: a.c, b.c, new.c, old.c).
        def crash_on_b(src, dest):
            if dest == self.root / "src/b.c":
                raise KeyboardInterrupt("crash")
            real_transfer(src, dest)

        # First simulate crash on src/b.c, then mark src/new.c=work and src/old.c=absent as if transferred.
        with patch.object(ws, "transfer", side_effect=crash_on_b), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)
        (self.root / "src/new.c").write_bytes(b"new-work\n")
        (self.root / "src/old.c").unlink()
        # User edits src/a.c to a conflicting third value.
        (self.root / "src/a.c").write_bytes(b"user-edit\n")

        status = self._cli("status", ident)
        self.assertTrue(status["accept_pending"])
        self.assertEqual(status["accept_transaction"]["conflicting_paths"], ["src/a.c"])
        self.assertIn(f"accept {ident}", status["accept_transaction"]["hint"])
        self.assertIn(f"accept {ident} --abort", status["accept_transaction"]["hint"])

        # Interrupt accept --abort while restoring src/old.c (after src/new.c was removed).
        def crash_restore_old(src, dest):
            if dest == self.root / "src/old.c":
                raise KeyboardInterrupt("abort interrupted")
            real_transfer(src, dest)

        with patch.object(ws, "transfer", side_effect=crash_restore_old), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident, abort_accept=True)
        self.assertTrue(marker.is_file())
        self.assertTrue(json.loads(marker.read_bytes()).get("aborting"))
        self.assertFalse((self.root / "src/new.c").exists())
        self.assertFalse((self.root / "src/old.c").exists())
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"user-edit\n")

        # Regular accept is refused once abort has started.
        acc_err = self._cli("accept", ident, ok=False)
        self.assertEqual(acc_err["error"], "accept_pending")
        self.assertIn(f"accept {ident} --abort", acc_err["detail"]["hint"])

        # Repeating accept --abort completes rollback and keeps conflicting user edit untouched.
        aborted = self._cli("accept", ident, extra_args=("--abort",))
        self.assertTrue(aborted["aborted"])
        self.assertEqual(aborted["status"], "review")
        self.assertEqual(aborted["reverted_paths"], ["src/old.c"])
        self.assertEqual(aborted["conflicting_paths"], ["src/a.c"])
        self.assertEqual(sorted(aborted["already_base_paths"]), ["src/b.c", "src/new.c"])
        self.assertFalse(marker.exists())
        self.assertEqual(state_path.read_bytes(), old_state)
        self.assertEqual(plan_path.read_bytes(), old_plan)
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"user-edit\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-base\n")
        self.assertEqual((self.root / "src/old.c").read_bytes(), b"old-base\n")
        self.assertFalse((self.root / "src/new.c").exists())

        # After abort, refresh-base and repeated accept both work cleanly once conflict is resolved.
        (self.root / "src/a.c").write_bytes(b"a-base\n")
        dep.write_bytes(b"new-dep\n")
        refreshed = self._cli("refresh-base", ident, dict(
            digest=res["changes"]["digest"], paths=["shared.py"], reason="dep after abort"))
        self.assertEqual(refreshed["status"], "review")
        receipt = self._cli("accept", ident)
        self.assertEqual(receipt["status"], "ready")
        self.assertEqual((self.root / "src/a.c").read_bytes(), b"a-work\n")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-work\n")
        self.assertEqual((self.root / "src/new.c").read_bytes(), b"new-work\n")
        self.assertFalse((self.root / "src/old.c").exists())
        self.assertEqual(dep.read_bytes(), b"new-dep\n")

    def test_defect_g_accept_tx_native_and_single_stage(self):
        # Single-stage OpenRouter mid-transfer crash + recovery.
        (self.root / "src/a.c").write_bytes(b"a-base\n")
        (self.root / "src/b.c").write_bytes(b"b-base\n")
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work", scope=["src/"]))
        ident = setup["id"]

        def worker(args, prompt, work, env, timeout, stats=None, budget_guard=None):
            (work / "src/a.c").write_bytes(b"a-work\n")
            (work / "src/b.c").write_bytes(b"b-work\n")
            return 0, events(REPORT), b""

        with patch.object(p, "process", side_effect=worker):
            o.handle(self.root, "run", ident)
        real_transfer = ws.transfer

        def crash_b(src, dest):
            if dest == self.root / "src/b.c":
                raise KeyboardInterrupt("crash")
            real_transfer(src, dest)

        with patch.object(ws, "transfer", side_effect=crash_b), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", ident)
        self.assertEqual(o.handle(self.root, "accept", ident)["status"], "complete")
        self.assertEqual((self.root / "src/b.c").read_bytes(), b"b-work\n")

        # Multi-stage native crash after state.json before plan.
        native = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- work",
            stages=[dict(tasks=["s1"], scope=["src/"]), dict(tasks=["s2"], scope=["src/"])]))
        nid = native["id"]
        o.handle(self.root, "run", nid)
        o.handle(self.root, "report", nid, dict(report=REPORT))
        plan_path = self.root / native["plan"]
        old_plan = plan_path.read_bytes()
        real_atomic = ws.atomic

        def crash_plan(path, content):
            if path == plan_path:
                raise KeyboardInterrupt("crash")
            real_atomic(path, content)

        with patch.object(ws, "atomic", side_effect=crash_plan), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "accept", nid)
        self.assertEqual(plan_path.read_bytes(), old_plan)
        self.assertEqual(self._cli("accept", nid)["status"], "ready")
        self.assertEqual(plan_path.read_bytes(), o.markdown(
            json.loads((self.root / ws.STATE / "runs" / nid / "state.json").read_bytes())))

    def test_defect_h_lock_owner_in_state_dir_and_lock_dir_empty(self):
        lock_dir = self.root / (ws.STATE + ".lock")
        owner_file = self.root / ws.STATE / "lock.json"
        with ws.lock(self.root):
            self.assertTrue(lock_dir.is_dir())
            # Lock directory must remain empty so installers can remove it via rmdir.
            self.assertEqual(list(lock_dir.iterdir()), [])
            self.assertTrue(owner_file.is_file())
            owner = json.loads(owner_file.read_bytes())
            self.assertEqual(owner["pid"], os.getpid())
            self.assertIn("T", owner["started_at"])
            with self.assertRaisesRegex(p.Failure, "project_busy") as exc:
                with ws.lock(self.root):
                    pass
            self.assertEqual(exc.exception.detail["pid"], os.getpid())
            self.assertEqual(exc.exception.detail["started_at"], owner["started_at"])
        self.assertFalse(lock_dir.exists())
        self.assertFalse(owner_file.exists())

    def test_defect_h_stale_lock_not_auto_removed_and_project_busy_reports_owner(self):
        setup = o.handle(self.root, "init", "", dict(
            command=f"$orchestrator provider=openrouter model={MODEL} -- work", scope=["src/"]))
        ident = setup["id"]
        # Spawn a short-lived process and wait for exit to get a guaranteed dead PID.
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", "pass"])
        dead_pid = child.pid
        child.wait(timeout=10)
        lock_dir = self.root / (ws.STATE + ".lock")
        owner_file = self.root / ws.STATE / "lock.json"
        lock_dir.mkdir()
        started = "2026-12-23T08:00:00+00:00"
        owner_file.write_text(json.dumps(dict(pid=dead_pid, started_at=started)), encoding="utf-8")

        out = self._cli("run", ident, ok=False)
        self.assertEqual(out["error"], "project_busy")
        self.assertEqual(out["detail"]["pid"], dead_pid)
        self.assertEqual(out["detail"]["started_at"], started)
        # Lock must NOT be auto-removed even if PID appears dead.
        self.assertTrue(lock_dir.is_dir())
        self.assertTrue(owner_file.is_file())
        # Continuing resume path must also expose owner metadata without removing the lock.
        out_resume = self._cli("resume", ok=False)
        self.assertEqual(out_resume["error"], "project_busy")
        self.assertEqual(out_resume["detail"]["pid"], dead_pid)
        self.assertTrue(lock_dir.is_dir())
        # Installer-style rmdir works because lock directory is empty.
        lock_dir.rmdir()
        self.assertFalse(lock_dir.exists())

        # Missing or corrupted lock.json still fails closed with project_busy.
        lock_dir.mkdir()
        owner_file.unlink()
        self.assertEqual(self._cli("run", ident, ok=False)["error"], "project_busy")
        self.assertTrue(lock_dir.is_dir())
        owner_file.write_bytes(b"{not-json")
        self.assertEqual(self._cli("run", ident, ok=False)["error"], "project_busy")
        self.assertTrue(lock_dir.is_dir())
        lock_dir.rmdir()
        owner_file.unlink()


class Stage4Defects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.file = self.root / "src/main.c"
        self.file.write_bytes(b"base\n")
        self.readme = self.root / "README.md"
        self.readme.write_bytes(b"readme-base\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {p.KEY: SECRET}))

    def _init_git(self, ignore=b"*.o\n"):
        (self.root / ".gitignore").write_bytes(ignore)
        env = ws.git_env()
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "t@example.com"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Test"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "init"], env=env, check=True)

    def _cli(self, action, name="", data=None, ok=True):
        args = [sys.executable, "-I", "-B", o.__file__, action]
        if name:
            args.append(name)
        payload = b"" if data is None else json.dumps(data).encode("utf-8")
        proc = subprocess.run(args, cwd=self.root, env=ws.git_env(), input=payload,
                              capture_output=True, timeout=20)
        out = json.loads(proc.stdout.decode("utf-8"))
        if ok:
            self.assertEqual(proc.returncode, 0, out)
        else:
            self.assertNotEqual(proc.returncode, 0, out)
        return out

    def test_defect_i_new_build_and_test_commands_recognized(self):
        cases = [
            ("riscv-wch-elf-gcc -c src/main.c -o main.o", [("build", "riscv-wch-elf-gcc")]),
            ("riscv-none-embed-gcc -mcpu=rv32ec src/main.c -o fw.elf", [("build", "riscv-none-embed-gcc")]),
            ("arm-none-eabi-g++ -std=c++17 src/app.cpp -o app.o", [("build", "arm-none-eabi-g++")]),
            ('"C:/tools/riscv-wch-elf-gcc.exe" -c src/main.c', [("build", "riscv-wch-elf-gcc")]),
            ("ninja", [("build", "ninja")]),
            ("ninja -C build -j4 all", [("build", "ninja")]),
            ("go build ./...", [("build", "go")]),
            ("go test ./...", [("test", "go")]),
            ("cargo check", [("build", "cargo")]),
            ("cargo check --workspace", [("build", "cargo")]),
            ("npm run test", [("test", "npm")]),
            ("pnpm run test", [("test", "pnpm")]),
            ("yarn run test --watch=false", [("test", "yarn")]),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(p.verification_commands(command), (expected, None))
                row = {}
                kind = expected[0][0]
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertTrue(row[kind + "_evidence"], (command, row))

    def test_defect_i_non_build_and_info_commands_ignored(self):
        ignored = [
            "make clean",
            "make distclean",
            "make mrproper",
            "make help",
            "make -C fw -j4 clean",
            "make -f custom.mk distclean",
            "make -n",
            "make -n all",
            "make --dry-run",
            "make -q",
            "make --version",
            "make -v",
            "make --help",
            "make -h",
            "ninja -n",
            "ninja -t clean",
            "ninja -t targets",
            "ninja clean",
            "ninja --version",
            "ninja --help",
            "riscv-wch-elf-gcc --version",
            "riscv-wch-elf-gcc --help",
            "riscv-wch-elf-gcc -v",
            "riscv-wch-elf-gcc -dumpversion",
            "riscv-wch-elf-gcc -E src/main.c",
            "gcc --version",
            "g++ --help",
            "cargo check --version",
            "cargo check --help",
            "cargo check --dry-run",
            "go build -n ./...",
            "go test -list . ./...",
            "go test -c ./...",
            "npm run test --version",
            "pnpm run test --help",
            "yarn run test --dry-run",
            "cmake --build build --target clean",
            "pio run -t clean",
        ]
        for command in ignored:
            with self.subTest(command=command):
                self.assertEqual(p.verification_commands(command), ([], None))
                row = {}
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertFalse(row["build_evidence"], (command, row))
                self.assertFalse(row["test_evidence"], (command, row))

        compound = [
            "make clean && make",
            "make && make clean",
            "riscv-wch-elf-gcc -c src/main.c && echo ok",
            "cargo check && go test ./...",
            "ninja | cat",
            "go build; echo done",
            "pnpm run test && echo ok",
        ]
        for command in compound:
            with self.subTest(command=command):
                checks, reason = p.verification_commands(command)
                self.assertTrue(checks, command)
                self.assertEqual(reason, "combined_command", (command, checks, reason))
                row = {}
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertFalse(row["build_evidence"], (command, row))
                self.assertFalse(row["test_evidence"], (command, row))

    def test_defect_j_native_scope_check_blocks_outside_scope_and_ignores_artifacts(self):
        self._init_git(b"*.o\n")
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- work", resolved_model="native-id", scope=["src/"]))
        ident = setup["id"]
        o.handle(self.root, "run", ident)
        baseline_path = self.root / ws.STATE / "runs" / ident / "1/native-base.json"
        self.assertTrue(baseline_path.is_file())

        # In-scope edit + outside-scope edit + caches/tool dirs/git-ignored artifact.
        self.file.write_bytes(b"edited\n")
        self.readme.write_bytes(b"outside-edit\n")
        (self.root / "build_out.o").write_bytes(b"ignored-obj\n")
        (self.root / "__pycache__").mkdir()
        (self.root / "__pycache__/tmp.pyc").write_bytes(b"pyc")
        (self.root / ".pytest_cache").mkdir()
        (self.root / ".pytest_cache/v").write_bytes(b"cache")
        (self.root / "node_modules/pkg").mkdir(parents=True)
        (self.root / "node_modules/pkg/index.js").write_bytes(b"js")

        res = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["report"]["issues"], ["outside_scope"])
        self.assertEqual(res["report"]["outside_scope"], ["README.md"])
        self.assertTrue(res["report"]["self_reported"])
        self.assertEqual(res["report"]["verification"], {"build": "self_reported", "tests": "self_reported"})
        self.assertTrue(res["metrics"]["self_reported"])
        # Never revert files automatically.
        self.assertEqual(self.readme.read_bytes(), b"outside-edit\n")
        self.assertEqual(self.file.read_bytes(), b"edited\n")

    def test_defect_j_native_baseline_persists_across_fix_and_retry(self):
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- work", resolved_model="native-id", scope=["src/"]))
        ident = setup["id"]
        o.handle(self.root, "run", ident)
        baseline_path = self.root / ws.STATE / "runs" / ident / "1/native-base.json"
        original_baseline = baseline_path.read_bytes()

        self.file.write_bytes(b"edited\n")
        self.readme.write_bytes(b"outside-1\n")
        first = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(first["status"], "blocked")
        self.assertEqual(first["report"]["outside_scope"], ["README.md"])

        # fix + run retry must NOT overwrite the stage's original baseline index.
        o.handle(self.root, "fix", ident, {"feedback": "check scope"})
        o.handle(self.root, "run", ident)
        self.assertEqual(baseline_path.read_bytes(), original_baseline)
        self.file.write_bytes(b"edited-2\n")
        second = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(second["status"], "blocked")
        self.assertEqual(second["report"]["outside_scope"], ["README.md"])

    def test_defect_j_native_acknowledge_outside_exits_blocked_and_tracks_re_edits(self):
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- work", resolved_model="native-id",
            stages=[dict(tasks=["s1"], scope=["src/"]), dict(tasks=["s2"], scope=["src/"])]))
        ident = setup["id"]
        plan_path = self.root / setup["plan"]
        o.handle(self.root, "run", ident)
        self.file.write_bytes(b"edited\n")
        self.readme.write_bytes(b"user-edit\n")
        blocked = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["report"]["outside_scope"], ["README.md"])

        # Wrong path list rejected.
        with self.assertRaisesRegex(p.Failure, "outside_scope_mismatch"):
            o.handle(self.root, "acknowledge-outside", ident,
                     {"paths": ["other.md"], "reason": "wrong"})

        ack = self._cli("acknowledge-outside", ident,
                        {"paths": ["README.md"], "reason": "My own edit"})
        self.assertEqual(ack["status"], "review")
        self.assertEqual(ack["acknowledged_paths"], ["README.md"])
        self.assertEqual(ack["remaining_issues"], [])
        self.assertTrue(ack["report"]["self_reported"])
        self.assertEqual(ack["report"]["verification"], {"build": "self_reported", "tests": "self_reported"})
        self.assertEqual(self.readme.read_bytes(), b"user-edit\n")
        self.assertIn("Status — review", plan_path.read_text(encoding="utf-8"))

        # Retry without touching README.md again stays clean.
        o.handle(self.root, "fix", ident, {"feedback": "polish"})
        o.handle(self.root, "run", ident)
        self.assertEqual(o.handle(self.root, "report", ident, dict(report=REPORT))["status"], "review")

        # Editing README.md again after acknowledgement re-triggers outside_scope.
        self.readme.write_bytes(b"user-edit-2\n")
        o.handle(self.root, "fix", ident, {"feedback": "polish again"})
        o.handle(self.root, "run", ident)
        reblocked = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(reblocked["status"], "blocked")
        self.assertEqual(reblocked["report"]["outside_scope"], ["README.md"])

        o.handle(self.root, "acknowledge-outside", ident,
                 {"paths": ["README.md"], "reason": "Second edit"})
        self.assertEqual(o.handle(self.root, "accept", ident)["status"], "ready")

        # Stage 2 creates a fresh baseline (previous acknowledged_outside cleared).
        o.handle(self.root, "run", ident)
        self.assertTrue((self.root / ws.STATE / "runs" / ident / "2/native-base.json").is_file())
        self.readme.write_bytes(b"stage2-outside\n")
        s2 = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(s2["status"], "blocked")
        self.assertEqual(s2["report"]["outside_scope"], ["README.md"])

    def test_defect_j_native_readonly_and_combined_issues(self):
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- inspect", resolved_model="native-id",
            readonly=True, scope=[]))
        ident = setup["id"]
        o.handle(self.root, "run", ident)
        (self.root / "notes.txt").write_bytes(b"oops\n")
        (self.root / "__pycache__").mkdir()
        (self.root / "__pycache__/ignored.pyc").write_bytes(b"pyc")
        res = o.handle(self.root, "report", ident, dict(report=dict(REPORT, tests="failed")))
        self.assertEqual(res["status"], "blocked")
        self.assertIn("outside_scope", res["report"]["issues"])
        self.assertIn("failed_tests", res["report"]["issues"])
        self.assertEqual(res["report"]["outside_scope"], ["notes.txt"])

        # Acknowledging notes.txt clears outside_scope but keeps failed_tests blocked.
        ack = o.handle(self.root, "acknowledge-outside", ident,
                       {"paths": ["notes.txt"], "reason": "My scratch file"})
        self.assertEqual(ack["status"], "blocked")
        self.assertEqual(ack["remaining_issues"], ["failed_tests"])
        self.assertNotIn("outside_scope", ack["report"]["issues"])

    def test_defect_j_native_legacy_without_baseline_and_skipped_claims(self):
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol -- work", resolved_model="native-id", scope=["src/"]))
        ident = setup["id"]
        o.handle(self.root, "run", ident)
        state_path = self.root / ws.STATE / "runs" / ident / "state.json"
        baseline_path = self.root / ws.STATE / "runs" / ident / "1/native-base.json"
        # Simulate a legacy delegated run saved before Stage 4 (no native_baseline).
        state = json.loads(state_path.read_bytes())
        state.pop("native_baseline", None)
        ws.save(state_path, state)
        baseline_path.unlink(missing_ok=True)
        self.readme.write_bytes(b"legacy-edit\n")
        res = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(res["status"], "review")
        self.assertTrue(res["report"]["self_reported"])
        self.assertEqual(res["report"]["verification"], {"build": "self_reported", "tests": "self_reported"})

        # A legacy run already mid-stage (stage_attempt >= 1, no baseline) must NOT capture a baseline on retry.
        o.handle(self.root, "fix", ident, {"feedback": "one more"})
        o.handle(self.root, "run", ident)
        self.assertFalse(baseline_path.exists())
        skipped = o.handle(self.root, "report", ident, dict(report=dict(REPORT, build="skipped", tests="skipped")))
        self.assertEqual(skipped["status"], "review")
        self.assertNotIn("self_reported", skipped["report"])
        self.assertNotIn("verification", skipped["report"])


class Stage5Defects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        (self.root / "src").mkdir()
        self.file = self.root / "src/main.c"
        self.file.write_bytes(b"base\n")
        self.readme = self.root / "README.md"
        self.readme.write_bytes(b"readme-base\n")
        self.enterContext(patch.object(os, "environ", dict(os.environ) | {p.KEY: SECRET}))

    def test_defect_0_ctest_and_mvn_dash_v_confirm_tests(self):
        confirmed = [
            ("ctest -V", [("test", "ctest")]),
            ("ctest -VV --output-on-failure", [("test", "ctest")]),
            ("mvn -V test", [("test", "mvn")]),
            ("mvn test", [("test", "mvn")]),
            ("mvn -B -V clean test", [("test", "mvn")]),
            ("cargo test -v", [("test", "cargo")]),
        ]
        for command, expected in confirmed:
            with self.subTest(confirmed=command):
                self.assertEqual(p.verification_commands(command), (expected, None))
                row = {}
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertTrue(row["test_evidence"], (command, row))

        ignored = [
            "pytest -V",
            "python -m pytest -V",
            "cargo test -V",
            "cargo check -V",
            "cargo build -V",
            "ctest -N",
            "ctest --version",
            "mvn -V",
            "mvn -v test",
            "mvn --version test",
            "mvn -h test",
            "mvn clean",
            "mvn test -DskipTests",
            "mvn test -Dmaven.test.skip=true",
        ]
        for command in ignored:
            with self.subTest(ignored=command):
                self.assertEqual(p.verification_commands(command), ([], None))
                row = {}
                p.interpret(0, events(REPORT, [dict(command=command, exit_code=0)]), b"", row)
                self.assertFalse(row["build_evidence"], (command, row))
                self.assertFalse(row["test_evidence"], (command, row))

    def test_defect_0_acknowledge_outside_accepts_empty_after_user_revert_at_limit(self):
        # iterations=0 simulates an already-exhausted fix budget.
        setup = o.handle(self.root, "init", "", dict(
            command="$orchestrator sol iterations=0 -- work", resolved_model="native-id",
            stages=[dict(tasks=["s1"], scope=["src/"]), dict(tasks=["s2"], scope=["src/"])]))
        ident = setup["id"]
        plan_path = self.root / setup["plan"]
        o.handle(self.root, "run", ident)
        self.file.write_bytes(b"in-scope\n")
        self.readme.write_bytes(b"accidental-outside\n")
        blocked = o.handle(self.root, "report", ident, dict(report=REPORT))
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["report"]["outside_scope"], ["README.md"])

        # Fix is blocked by exhausted correction limit.
        with self.assertRaisesRegex(p.Failure, "correction_limit"):
            o.handle(self.root, "fix", ident, {"feedback": "revert README.md"})

        # While README.md is still modified, paths=[] must be rejected.
        with self.assertRaisesRegex(p.Failure, "outside_scope_mismatch"):
            o.handle(self.root, "acknowledge-outside", ident, {"paths": [], "reason": "not yet reverted"})

        # User reverts README.md back to baseline; now no unacknowledged outside edits remain.
        self.readme.write_bytes(b"readme-base\n")
        with self.assertRaisesRegex(p.Failure, "outside_scope_mismatch"):
            o.handle(self.root, "acknowledge-outside", ident, {"paths": ["README.md"], "reason": "stale list"})

        cleared = o.handle(self.root, "acknowledge-outside", ident,
                           {"paths": [], "reason": "User reverted README.md"})
        self.assertEqual(cleared["status"], "review")
        self.assertEqual(cleared["acknowledged_paths"], [])
        self.assertEqual(cleared["remaining_issues"], [])
        self.assertIn("Status — review", plan_path.read_text(encoding="utf-8"))
        self.assertEqual(o.handle(self.root, "status", ident)["corrections"], 0)
        self.assertEqual(o.handle(self.root, "accept", ident)["status"], "ready")

    def test_defect_l_reserved_names_use_os_path_or_fallback_without_deprecation(self):
        bundle_fixture = json.loads((Path(__file__).resolve().parents[1] / "tests/fixtures/planbundle-v1.json").read_bytes())
        (self.root / "src/count.py").write_bytes(b"x = 1\n")
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/test_count.py").write_bytes(b"def test_ok(): pass\n")

        for simulate_missing in (False, True):
            with self.subTest(simulate_missing=simulate_missing), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                cm = patch.object(os.path, "isreserved", None, create=True) if simulate_missing else nullcontext()
                with cm:
                    for bad in ("con", "NUL.txt", "lpt1.md", "src/COM9", "conin$"):
                        with self.assertRaisesRegex(p.Failure, "unsafe_path"):
                            ws.child(self.root, bad)
                    self.assertEqual(ws.child(self.root, "src/con1.c"), self.root / "src/con1.c")
                    with self.assertRaisesRegex(p.Failure, "invalid_bundle"):
                        planbundle.identifier("nul")
                    bad_bundle = json.loads(json.dumps(bundle_fixture))
                    bad_bundle["stages"][0]["scope"] = ["src/CON.py"]
                    with self.assertRaisesRegex(p.Failure, "invalid_bundle_path"):
                        planbundle.validate(self.root, bad_bundle)
                    planbundle.validate(self.root, bundle_fixture)
                reserved_warnings = [w for w in caught if "is_reserved" in str(w.message)]
                self.assertEqual(reserved_warnings, [], reserved_warnings)


class CatalogNetwork(unittest.TestCase):
    def test_endpoint_check(self):
        model = "z-ai/glm-5.3-flash"
        tag = "crusoe/fp4"
        entry = dict(id=model, supported_parameters=["tools"], reasoning={"supported_efforts": ["high"]})
        selected = dict(tag=tag, status=0, context_length=1234, quantization="fp4",
                        provider_name="Crusoe", supported_parameters=["tools", "reasoning"])
        def check(endpoint, **changes):
            data = dict(id=model, endpoints=[dict(selected, **changes)])
            with patch.object(p, "catalog_data", side_effect=[[entry], data]) as get:
                info = o.handle(None, "check", data=dict(model=model, endpoint=endpoint, effort="high"))
                self.assertEqual(get.call_args.args[0], f"/models/{model}/endpoints")
                return info
        self.assertEqual(check(tag)["context"], 1234)
        for bad in ["crusoe", "crusoe/fp8"]:
            with self.assertRaisesRegex(p.Failure, "endpoint_unavailable") as exc:
                check(bad)
            self.assertEqual(exc.exception.detail, [tag])
        with self.assertRaisesRegex(p.Failure, "endpoint_unavailable"):
            check(tag, status=1)
        with self.assertRaisesRegex(p.Failure, "tools_unavailable"):
            check(tag, supported_parameters=[])
        with self.assertRaisesRegex(p.Failure, "unsupported_effort"):
            check(tag, supported_parameters=["tools"])
        model = MODEL + ":free"
        entry.update(id=model, pricing=dict(prompt="0", completion="0"))
        with self.assertRaisesRegex(p.Failure, "free_unconfirmed"):
            check(tag, pricing=dict(prompt="0.1", completion="0"))

    def test_safe_failure_details(self):
        for exc, reason in [(TimeoutError(SECRET), "timeout"), (p.URLError(socket.gaierror(SECRET)), "dns"),
                            (p.URLError(SECRET), "request_failed")]:
            with patch.object(p, "urlopen", side_effect=exc), self.assertRaisesRegex(p.Failure, "network") as err:
                p.catalog(MODEL, None)
            self.assertEqual(err.exception.detail, {"source": "catalog", "reason": reason})


if __name__ == "__main__":
    unittest.main(verbosity=2)
