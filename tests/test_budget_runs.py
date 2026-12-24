"""Offline end-to-end budget pause and resume tests, with fresh controller processes."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve()
SCRIPTS = HERE.parents[1] / ".agents/skills/orchestrator/scripts"
sys.path.insert(0, str(SCRIPTS))
import orchestrator as o
import provider as p
import workspace as ws

SECRET = "dummy-budget-flow-test-key"
CMD = "$orchestrator provider=openrouter model=example/test"
GUARD = " reserve_usd=0.50 budget_interval=60"
REASON = "low_balance"


def fixture_main():
    """Inject host-only fakes, not controller state or a real worker process."""
    sys.argv.pop(1)
    mode = os.environ["TEST_BUDGET_MODE"]
    trace = Path(os.environ["TEST_BUDGET_TRACE"])

    def event(*parts):
        with trace.open("a", encoding="utf-8") as f:
            f.write(json.dumps(parts) + "\n")

    def denied():
        return p.Failure("budget_pause", {"reason": REASON, "remaining_usd": "0.10", "reserve_usd": "0.50"})

    def check(budget):
        event("balance")
        if mode in ("no_access", "legacy"):
            raise AssertionError("This operation may not query the key limit")
        if mode == "low":
            raise denied()

    def usage():
        event("usage")
        return 2.5

    written, captured = threading.Event(), threading.Event()

    def checkpoint_once(sandbox, folder, state, row, stop, baseline):
        if not written.wait(5):
            return
        try:
            o.checkpoint(sandbox, folder, state, row, baseline, o.activity(sandbox))
        finally:
            captured.set()

    def fake_run(work, prompt, model, effort, stats, unchanged, *args, **kwargs):
        guarded = kwargs.get("budget") is not None
        stage = stats["stage"]
        event("worker", stage, guarded)
        if mode in ("low", "no_access"):
            raise AssertionError("Unexpected paid dispatch")
        stats["launches"] = 1
        checkfile = work / o.PROGRESS
        marks = checkfile.read_text(encoding="utf-8")
        count = marks.count("] T")
        if mode == "partial_fix":
            checkfile.write_text(marks.replace("- [ ] F1.", "- [x] F1."), encoding="utf-8")
            written.set()
            assert captured.wait(5)
            checkfile.write_text("- [", encoding="utf-8")  # interrupted during the next write
            raise denied()
        if mode == "finish_fix":
            assert "- [x] F1." in marks and "- [ ] F2." in marks
        if mode == "partial":
            (work / "part.txt").write_text("unfinished", encoding="utf-8")
            checkfile.write_text(marks.replace("- [ ] T1.", "- [x] T1."), encoding="utf-8")
            (work / o.NOTES).write_text("Finish second item.", encoding="utf-8")
            raise denied()
        if mode == "finish_partial":
            assert (work / "part.txt").read_text(encoding="utf-8") == "unfinished"
            assert "- [x] T1." in marks and "- [ ] T2." in marks
            assert "Finish second item." in (work / o.NOTES).read_text(encoding="utf-8")
        (work / "part.txt").write_text("finished stage " + str(stage), encoding="utf-8")
        checkfile.write_text(marks.replace("- [ ]", "- [x]"), encoding="utf-8")
        return {"summary": "Finished work", "build": "skipped", "tests": "skipped",
                "status": "done", "done": list(range(1, count + 1))}

    os.environ[p.KEY] = SECRET
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network forbidden")), \
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("network forbidden")), \
            patch.object(p, "check_budget", side_effect=check), patch.object(p, "run", side_effect=fake_run), \
            patch.object(p, "probe_mxc", return_value={"status": "passed"}), \
            patch.object(o, "monitor", checkpoint_once if mode == "partial_fix" else o.monitor), \
            patch.object(p, "key_usage", side_effect=usage):
        return o.main()


class BudgetFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.root.mkdir()
        self.file = self.root / "part.txt"
        self.file.write_text("original", encoding="utf-8")
        self.trace = self.root.parent / "host-trace.jsonl"

    def cli(self, action, name=None, data=None, mode="no_access", root=None):
        env = dict(os.environ, TEST_BUDGET_TRACE=str(self.trace), TEST_BUDGET_MODE=mode,
                   OPENROUTER_API_KEY=SECRET)
        cmd = [sys.executable, "-I", "-B", str(HERE), "--fixture", action] + ([name] if name else [])
        run = subprocess.run(cmd, input=json.dumps(data).encode() if data is not None else b"",
                             cwd=root or self.root, env=env, capture_output=True, timeout=30)
        self.assertNotIn(SECRET.encode(), run.stdout + run.stderr)
        self.assertTrue(run.stdout.strip(), run.stderr.decode(errors="replace"))
        self.assertIn(run.returncode, (0, 1), run.stderr.decode(errors="replace"))
        return json.loads(run.stdout)

    def start(self, title="work", stages=None, command=None):
        spec = {"command": command or (CMD + GUARD + " -- " + title), "scope": ["part.txt"]}
        if stages:
            spec["stages"] = [{"tasks": tasks, "scope": ["part.txt"]} for tasks in stages]
        result = self.cli("init", data=spec)
        self.assertIn("id", result, result)
        return result["id"]

    def state(self, name):
        return json.loads((self.root / ws.STATE / "runs" / name / "state.json").read_bytes())

    def events(self, kind):
        if not self.trace.exists():
            return []
        rows = [json.loads(s) for s in self.trace.read_text(encoding="utf-8").splitlines()]
        return [r[1:] for r in rows if r[0] == kind]

    def test_opt_in_and_explicit_command_grammar(self):
        for action in ("resume", "status"):
            self.assertEqual(self.cli("parse", data={"command": "$orchestrator " + action})["action"], action)
        self.assertNotIn("action", self.cli("parse", data={"command": CMD + " -- explain $orchestrator resume"}))
        for opts in (" reserve_usd=0", " reserve_usd=-1", " reserve_usd=NaN", " reserve_usd=Infinity",
                     " reserve_usd=1 budget_interval=0", " reserve_usd=1 budget_interval=3601"):
            with self.subTest(opts=opts):
                self.assertIn("error", self.cli("parse", data={"command": CMD + opts + " -- work"}))
        # budget_interval no longer requires reserve_usd on paid OpenRouter models (defaults to 0.50 USD).
        interval_only = self.cli("parse", data={"command": CMD + " budget_interval=30 -- work"})
        self.assertEqual(interval_only["budget"], dict(reserve_usd="0.50", poll_seconds=30, grace_seconds=5))
        # :free with budget_interval and no reserve_usd still requires reserve_usd.
        self.assertIn("error", self.cli("parse", data={"command": CMD + ":free budget_interval=60 -- work"}))
        self.assertIn("error", self.cli("parse", data={"command": "$orchestrator model=sol" + GUARD + " -- work"}))
        self.assertIn("error", self.cli("parse", data={"command": "$orchestrator model=sol budget_interval=60 -- work"}))
        parsed = self.cli("parse", data={"command": CMD + GUARD + " -- проверка"})
        self.assertEqual(parsed.get("task"), "проверка")

    def test_low_before_dispatch_repeated_resume_without_id(self):
        ident = self.start("Translate a guide")
        self.assertEqual(self.cli("run", ident, mode="low")["status"], "paused_budget")
        state = self.state(ident)
        self.assertEqual(state["status"], "paused_budget", state)
        self.assertEqual(state["attempt"], 0)
        summary = self.cli("status")
        self.assertIn("Translate a guide", json.dumps(summary))
        self.assertIn("paused_budget", json.dumps(summary))
        self.assertIn("$orchestrator resume", json.dumps(summary))
        self.assertEqual(self.cli("resume", mode="low")["status"], "paused_budget")
        self.assertEqual(self.state(ident)["status"], "paused_budget")
        self.assertEqual(self.events("worker"), [])
        self.cli("resume", mode="finish")
        self.assertEqual(self.state(ident)["status"], "review")
        self.assertEqual(self.events("worker"), [[1, True]])
        self.cli("resume")  # already reviewed, must not dispatch again.
        self.assertEqual(self.events("worker"), [[1, True]])
        self.assertEqual(self.file.read_text(), "original")
        self.assertEqual(self.cli("accept", ident)["status"], "complete")
        self.assertEqual(self.file.read_text(), "finished stage 1")

    def test_mid_attempt_preserves_partial_work_and_accepted_stage_across_sessions(self):
        ident = self.start(stages=[["stage one"], ["checkpoint one", "checkpoint two"]])
        self.assertEqual(self.cli("run", ident, mode="finish")["status"], "review")
        self.assertEqual(self.cli("accept", ident)["status"], "ready")
        self.cli("run", ident, mode="partial")
        paused = self.state(ident)
        self.assertEqual(paused["status"], "paused_budget", paused)
        self.assertEqual(paused["done"], [1])
        self.assertEqual(len(paused["history"]), 1)
        self.assertEqual(self.file.read_text(), "finished stage 1")
        self.assertIn("error", self.cli("accept", ident))
        self.cli("resume", mode="finish_partial")
        done = self.state(ident)
        self.assertEqual(done["status"], "review", done)
        self.assertEqual(done["id"], ident)
        self.assertEqual(paused["history"], done["history"])
        self.assertEqual(self.events("worker"), [[1, True], [2, True], [2, True]])
        self.assertEqual(self.cli("accept", ident)["status"], "complete")
        self.assertEqual(self.file.read_text(), "finished stage 2")

    def test_fix_checklist_uses_both_lists_from_last_good_checkpoint(self):
        ident = self.start()
        self.assertEqual(self.cli("run", ident, mode="finish")["status"], "review")
        self.cli("fix", ident, {"feedback": "Two fixes", "findings": [{"summary": "First"}, {"summary": "Second"}]})
        self.assertEqual(self.cli("run", ident, mode="partial_fix")["status"], "paused_budget")
        state = self.state(ident)
        self.assertEqual((state["done"], state["fix_done"]), ([1], [1]))
        self.assertEqual(state["budget_pause"]["fix_done"], [1])
        for bad in (dict(attempt=0), dict(stage=2), dict(stage_attempt=0), dict(fix_done=[2]), dict(done=[])):
            candidate = dict(state, fix_done=[], interim_report=dict(state["interim_report"], **bad))
            self.assertEqual(o.last_checklist(candidate), ([1], []), bad)
        self.cli("resume", mode="finish_fix")
        self.assertEqual(self.state(ident)["fix_done"], [1, 2])

    def test_interrupted_multistage_pause_repairs_only_recorded_pair(self):
        ident = self.start(stages=[["stage one"], ["stage two"]])
        run = self.root / ws.STATE / "runs" / ident
        plan = self.root / ws.STATE / "plans" / (ident + ".md")
        marker = run / "plan-update.json"
        old_plan = plan.read_bytes()
        atomic = ws.atomic

        def interrupt(path, content):
            if path == plan:
                raise KeyboardInterrupt
            atomic(path, content)

        with patch.object(p, "check_budget", side_effect=p.Failure("budget_pause", {"reason": REASON})), \
                patch.object(ws, "atomic", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            o.handle(self.root, "run", ident)
        self.assertTrue(marker.exists())
        self.assertEqual(old_plan, plan.read_bytes())
        self.assertEqual(self.cli("status")["status"], "paused_budget")  # observe without repairing
        self.assertEqual(old_plan, plan.read_bytes())
        journal = marker.read_bytes()
        marker.write_text(json.dumps(dict(json.loads(journal), id="0" * 16)))
        self.assertEqual(self.cli("resume")["error"], "plan_transaction_changed")
        marker.write_bytes(journal)
        state_file = run / "state.json"
        saved = state_file.read_bytes()
        state_file.write_text(json.dumps(dict(json.loads(saved), readonly=True)), encoding="utf-8")
        self.assertEqual(self.cli("resume")["error"], "state_changed")
        state_file.write_bytes(saved)
        plan.write_bytes(old_plan + b"manual edit")
        self.assertEqual(self.cli("resume")["error"], "plan_changed")
        self.assertEqual(plan.read_bytes(), old_plan + b"manual edit")
        self.assertEqual(self.events("worker"), [])
        plan.write_bytes(old_plan)
        self.assertEqual(self.cli("resume", mode="finish")["status"], "review")
        self.assertFalse(marker.exists())
        self.assertEqual(plan.read_bytes(), o.markdown(self.state(ident)))
        self.assertEqual(self.events("worker"), [[1, True]])
        self.assertEqual(self.file.read_text(), "original")

    def test_changed_project_or_saved_work_blocks_resumption(self):
        ident = self.start(stages=[["checkpoint one", "checkpoint two"]])
        self.cli("run", ident, mode="partial")
        state = self.state(ident)
        self.assertEqual(state["status"], "paused_budget")
        self.file.write_text("external edit")
        self.assertIn("error", self.cli("resume", mode="finish_partial"))
        self.assertEqual(self.events("worker"), [[1, True]])
        self.assertEqual(self.state(ident)["status"], "paused_budget")
        self.file.write_text("original")
        work = self.root / ws.STATE / "runs" / ident / "1" / state.get("work_snapshot", "work")
        (work / "part.txt").write_text("different saved bytes")
        self.assertIn("error", self.cli("resume", mode="finish_partial"))
        self.assertEqual(self.events("worker"), [[1, True]])
        self.assertEqual(self.state(ident)["status"], "paused_budget")

    def test_selection_is_local_and_never_uses_recency_to_dispatch(self):
        self.start("First task")
        self.start("Second task")
        for action in ("status", "resume"):
            result = self.cli(action)
            self.assertEqual(result["status"], "selection_required", result)
            self.assertEqual(len(result["runs"]), 2)
            for title in ("First task", "Second task"):
                self.assertIn(title, json.dumps(result))
        other = self.root.parent / "other-project"
        other.mkdir()
        for action in ("status", "resume"):
            result = self.cli(action, root=other)
            self.assertNotIn("First task", json.dumps(result))
            self.assertNotIn("Second task", json.dumps(result))
            self.assertEqual(result, {"status": "no_runs", "runs": []})
        self.assertEqual(self.events("balance"), [])
        self.assertEqual(self.events("worker"), [])

    def test_running_controller_shows_status_without_duplicate(self):
        ident = self.start("Live task")
        run = self.root / ws.STATE / "runs" / ident
        state = self.state(ident)
        state.update(status="running", controller_pid=os.getpid())
        ws.save(run / "state.json", state)
        lock = self.root / (ws.STATE + ".lock")
        lock.mkdir()
        try:
            self.assertIn("running", json.dumps(self.cli("resume")))
        finally:
            lock.rmdir()
        self.assertEqual(self.state(ident)["status"], "running")
        self.assertEqual(self.events("balance"), [])
        self.assertEqual(self.events("worker"), [])

    def test_guard_disabled_and_usage_backwards_compatible(self):
        # Paid OpenRouter without reserve_usd now uses the default 0.50 USD guard.
        ident = self.start(command=CMD + " -- paid-default")
        self.assertEqual(self.state(ident)["budget"]["reserve_usd"], "0.50")
        self.assertEqual(self.cli("run", ident, mode="finish")["status"], "review")
        self.assertEqual(self.events("worker"), [[1, True]])
        self.assertEqual(self.cli("usage"), {"key_usage_usd": 2.5})
        # :free without explicit reserve_usd runs without a budget guard.
        free_id = self.start(command=CMD + ":free -- free-run")
        self.assertNotIn("budget", self.state(free_id))
        self.assertEqual(self.cli("run", free_id, mode="legacy")["status"], "review")
        self.assertEqual(self.events("worker"), [[1, True], [1, False]])
        native = self.start(command="$orchestrator sol -- native")
        self.assertIn("message", self.cli("run", native, mode="legacy"))
        # Native OpenAI and :free never trigger balance checks (only the 1 paid OpenRouter run did).
        self.assertEqual(len(self.events("balance")), 1)


if __name__ == "__main__":
    if "--fixture" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.exit(fixture_main())
    unittest.main(verbosity=2)
