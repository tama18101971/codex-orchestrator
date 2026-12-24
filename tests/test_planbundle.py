"""Offline PlanBundle v1 checks at the orchestrator CLI boundary."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / ".agents/skills/orchestrator/scripts/orchestrator.py"
FIXTURE = REPO / "tests/fixtures/planbundle-v1.json"


class BundleCli(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / ".codex-orchestrator"
        self.path = self.state / "planning/line-count/1/bundle.json"
        self.path.parent.mkdir(parents=True)
        self.bundle = json.loads(FIXTURE.read_bytes())
        self.base = dict(plan_id="line-count", revision=1, execution=dict(model="demo", provider="openai"))
        self.write(self.bundle)
        # A fake key is not needed. Guard against accidental credential use.
        self.env = {k: v for k, v in os.environ.items() if k.upper() != "OPENROUTER_API_KEY"}
        self.env["PYTHONUTF8"] = "1"

    def write(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")}

    def call(self, cmd, data=None, ok=True, cwd=None, name=None):
        args = [sys.executable, "-B", str(SCRIPT), cmd]
        if name:
            args.append(name)
        run = subprocess.run(args, cwd=cwd or self.root, env=self.env,
                             input=json.dumps(self.base if data is None else data).encode(),
                             capture_output=True, timeout=20)
        payload = json.loads(run.stdout)
        if ok is not None:
            self.assertEqual(run.returncode == 0, ok, (run.stderr, payload))
        return payload

    def approved(self):
        return dict(self.base, approval=self.call("bundle-preview")["approval"])

    def test_preview_offline_and_side_effect_free(self):
        before = self.snapshot()
        out = self.call("bundle-preview")
        digest = hashlib.sha256(json.dumps(self.bundle, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        self.assertEqual(out["sha256"], digest)
        content = {"plan_id":"line-count", "revision":1, "sha256":digest}
        self.assertEqual(out["content_approval"], content)
        self.assertEqual(out["execution"], dict(provider="openai", model="demo", effort="high", iterations=3))
        route_digest = hashlib.sha256(json.dumps(out["execution"], sort_keys=True,
                                                 separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(out["approval"], dict(content, execution_sha256=route_digest))
        self.assertEqual(self.snapshot(), before)
        stages = out["init"]["stages"]
        self.assertEqual([s["scope"] for s in stages], [["src/count.py"], ["tests/test_count.py"]])
        for source, mapped in zip(self.bundle["stages"], stages):
            self.assertIn(source["criteria"][0]["evidence"], json.dumps(mapped))
        self.path.write_text(json.dumps(self.bundle, indent=4), encoding="utf-8")
        self.assertEqual(self.call("bundle-preview")["sha256"], digest)

    def test_import_needs_exact_external_confirmation(self):
        approved = self.approved()
        before = self.snapshot()
        self.assertEqual(self.call("bundle-import", ok=False)["error"], "bundle_approval_required")
        for field, value in (("revision", 2), ("plan_id","different"), ("sha256","1"*64), ("execution_sha256","f"*64)):
            wrong = deepcopy(approved)
            wrong["approval"][field] = value
            self.assertEqual(self.call("bundle-import", wrong, ok=False)["error"], "bundle_approval_mismatch")
        self.assertEqual(self.snapshot(), before)
        self.write(dict(self.bundle, approved=True))
        self.assertIn("error", self.call("bundle-preview", ok=False))
        self.assertFalse((self.state / "runs").exists())

    def test_first_import_binds_every_execution_setting_before_any_write(self):
        opts = dict(provider="openrouter", model="example/test", effort="high", endpoint="example",
                    iterations=2, reserve_usd="1.25", budget_interval=30)
        preview = self.call("bundle-preview", dict(self.base, execution=opts))
        # Even with an existing lock, stale settings fail validation before lock acquisition.
        (self.root / ".codex-orchestrator.lock").mkdir()
        before = self.snapshot()
        for change in (dict(model="other"), dict(effort="low"), dict(endpoint="other"),
                       dict(iterations=3), dict(reserve_usd="1.24"), dict(budget_interval=31)):
            with self.subTest(change=change):
                req = dict(self.base, execution=dict(opts, **change), approval=preview["approval"])
                self.assertEqual(self.call("bundle-import", req, ok=False)["error"], "bundle_approval_mismatch")
        self.assertEqual(self.snapshot(), before)
        (self.root / ".codex-orchestrator.lock").rmdir()
        before = self.snapshot()
        provider_only = dict(self.base, execution=dict(model="demo", effort="high", provider="openrouter"),
                             approval=self.approved()["approval"])
        self.assertEqual(self.call("bundle-import", provider_only, ok=False)["error"], "bundle_approval_mismatch")
        self.assertEqual(self.snapshot(), before)

    def test_equivalent_defaults_and_decimal_spellings_share_execution_confirmation(self):
        execution = dict(model="example/test", provider="openrouter", reserve_usd="001.2500")
        original = self.call("bundle-preview", dict(self.base, execution=execution))
        explicit = dict(self.base, execution=dict(execution, reserve_usd="1.25", budget_interval=60, iterations=3))
        self.assertEqual(original["execution"]["budget"], dict(reserve_usd="1.25", poll_seconds=60, grace_seconds=5))
        self.assertEqual(self.call("bundle-preview", explicit)["approval"], original["approval"])
        req = dict(explicit, approval=original["approval"])
        self.assertTrue(self.call("bundle-import", req)["imported"])
        self.assertFalse(self.call("bundle-import", dict(req, execution=execution))["imported"])
        implicit = self.call("bundle-preview", dict(self.base, execution=dict(model="demo")))
        defaults = self.call("bundle-preview", dict(self.base, execution=dict(model="demo", provider="openai",
                                                                              effort="high", iterations=3)))
        self.assertEqual(implicit["approval"], defaults["approval"])

    def test_idempotent_import_separate_from_execution(self):
        data = self.approved()
        result = self.call("bundle-import", data)
        self.assertTrue(result["imported"])
        run_id = result["id"]
        run_state = json.loads((self.state / "runs" / run_id / "state.json").read_bytes())
        self.assertEqual(run_state["plan_bundle"]["sha256"], data["approval"]["sha256"])
        self.assertEqual(run_state["status"], "ready")
        self.assertEqual(run_state["attempt"], 0)
        self.assertTrue((self.root / result["plan"]).is_file())
        second = self.call("bundle-import", data)
        self.assertEqual(second["id"], run_id)
        self.assertFalse(second["imported"])
        self.assertEqual(len(list((self.state/"runs").iterdir())), 1)
        changed = dict(data, execution=dict(provider="openai",model="other"))
        self.assertEqual(self.call("bundle-import", changed, ok=False)["error"], "bundle_approval_mismatch")
        fresh = self.call("bundle-preview", {k: v for k, v in changed.items() if k != "approval"})
        changed["approval"] = fresh["approval"]
        self.assertEqual(self.call("bundle-import", changed, ok=False)["error"], "bundle_execution_changed")
        self.write(dict(self.bundle, goal="Count words instead."))
        changed = self.approved()
        self.assertEqual(self.call("bundle-import", changed, ok=False)["error"], "bundle_revision_changed")

    def test_validation_errors_write_nothing(self):
        mutations = [
            lambda b: b.update(schema_version=2),
            lambda b: b.update(blocking_questions=["What is a line?"]),
            lambda b: b["stages"][0].update(criteria=[]),
            lambda b: b["stages"][0].update(depends_on=["verify"]),
            lambda b: b["requirements"].append({"id":"orph","text":"Uncovered"}),
            lambda b: b["stages"][0].update(scope=["src/../outside"]),
            lambda b: b["stages"][0].update(scope=[".git/config"]),
            lambda b: b["stages"][0].update(host_commands={"bad":"echo not-executed"}),
            lambda b: b["stages"][1]["criteria"][0].update(id="review-count"),
            lambda b: b["stages"][1]["criteria"][0].update(type="approval"),
            lambda b: b["stages"][1]["criteria"][0].update(type="automatic", kind="tests"),
            lambda b: b.update(project_type="graphics"),
        ]
        for n, change in enumerate(mutations):
            with self.subTest(case=n):
                b = deepcopy(self.bundle)
                change(b)
                self.write(b)
                before = self.snapshot()
                self.assertIn("error", self.call("bundle-preview", ok=False))
                self.assertEqual(self.snapshot(), before)

    def test_linked_scope_refused(self):
        with tempfile.TemporaryDirectory() as outside:
            try:
                (self.root/"src").symlink_to(outside, target_is_directory=True)
            except OSError:
                if os.name == "nt":
                    made = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.root / "src"), outside],
                                          capture_output=True, timeout=10)
                    if made.returncode:
                        self.skipTest("directory junction unavailable")
                else:
                    self.skipTest("directory symlink unavailable")
            self.assertIn("error", self.call("bundle-preview", ok=False))
            self.assertFalse((self.state/"runs").exists())

    def test_transfer_checks_and_opt_in_budget(self):
        self.bundle["stages"][0]["criteria"][0].update(type="automatic", kind="tests")
        self.write(self.bundle)
        self.assertIn("error", self.call("bundle-preview", ok=False))
        inp = dict(self.base, execution=dict(provider="openrouter", model="example/test", reserve_usd="1.25"))
        out = self.call("bundle-preview", inp)
        self.assertEqual(out["init"]["stages"][0]["required_checks"]["review-count"], "tests")
        first = self.call("bundle-import", dict(inp, approval=out["approval"]))
        run = json.loads((self.state/"runs"/first["id"]/"state.json").read_bytes())
        self.assertEqual(run["budget"]["reserve_usd"], "1.25")
        self.assertEqual(run["attempt"], 0)

    def test_default_openrouter_budget_in_route_and_legacy_reimport(self):
        paid_exec = dict(provider="openrouter", model="example/test")
        preview = self.call("bundle-preview", dict(self.base, execution=paid_exec))
        expected_budget = dict(reserve_usd="0.5", poll_seconds=60, grace_seconds=5)
        self.assertEqual(preview["execution"]["budget"], expected_budget)
        explicit_default = self.call("bundle-preview", dict(self.base, execution=dict(paid_exec, reserve_usd="0.50")))
        self.assertEqual(explicit_default["approval"], preview["approval"])
        explicit_other = self.call("bundle-preview", dict(self.base, execution=dict(paid_exec, reserve_usd="1.00")))
        self.assertNotEqual(explicit_other["approval"]["execution_sha256"], preview["approval"]["execution_sha256"])

        # :free without reserve_usd keeps no budget in route.
        free_preview = self.call("bundle-preview", dict(self.base, execution=dict(provider="openrouter", model="example/test:free")))
        self.assertNotIn("budget", free_preview["execution"])

        # Simulate a bundle imported BEFORE default budget was added (no budget in receipt, state, or plan).
        run_id = hashlib.sha256(b"planbundle-v1:line-count:1").hexdigest()[:16]
        content = dict(plan_id="line-count", revision=1, sha256=preview["sha256"])
        legacy_route = dict(provider="openrouter", model="example/test", effort=None, iterations=3)
        legacy_approval = dict(content, execution_sha256=hashlib.sha256(
            json.dumps(legacy_route, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest())
        # Old approval without budget is rejected now that budget is part of execution_sha256.
        self.assertEqual(
            self.call("bundle-import", dict(self.base, execution=paid_exec, approval=legacy_approval), ok=False)["error"],
            "bundle_approval_mismatch",
        )
        # Import once with the current approval, then downgrade receipt/state/plan to pre-change layout.
        first = self.call("bundle-import", dict(self.base, execution=paid_exec, approval=preview["approval"]))
        self.assertEqual(first["id"], run_id)
        receipt_path = self.state / "imports/line-count/1.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt["execution"] = legacy_route
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        state_path = self.state / "runs" / run_id / "state.json"
        saved = json.loads(state_path.read_bytes())
        saved.pop("budget", None)
        state_path.write_text(json.dumps(saved), encoding="utf-8")
        plan_path = self.root / first["plan"]
        # Match markdown() spacing and LF endings: remove the blank line and OpenRouter reserve line.
        raw_plan = plan_path.read_bytes().replace(b"\n\nOpenRouter reserve: 0.50 USD; poll: 60 s", b"")
        plan_path.write_bytes(raw_plan)

        # Re-importing the pre-change bundle succeeds idempotently with no conflict or second run.
        reimported = self.call("bundle-import", dict(self.base, execution=paid_exec, approval=preview["approval"]))
        self.assertEqual(reimported["id"], run_id)
        self.assertFalse(reimported["imported"])
        self.assertEqual([item.name for item in (self.state / "runs").iterdir()], [run_id])
        # Trying to re-import with a non-default reserve still fails as execution changed.
        self.assertEqual(
            self.call("bundle-import", dict(self.base, execution=dict(paid_exec, reserve_usd="1.00"),
                                            approval=explicit_other["approval"]), ok=False)["error"],
            "bundle_execution_changed",
        )

    def test_concurrent_imports_never_create_duplicate_runs(self):
        data = self.approved()
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.call("bundle-import", data, ok=None), range(2)))
        self.assertTrue(any("id" in r for r in result), result)
        for out in result:
            if "error" in out:
                self.assertEqual(out["error"], "project_busy")
        final = self.call("bundle-import", data)
        self.assertEqual({row["id"] for row in result if "id" in row}, {final["id"]})
        self.assertEqual([p.name for p in (self.state/"runs").iterdir()], [final["id"]])

    def test_interrupted_import_recovers_only_a_pending_receipt(self):
        data = self.approved()
        first = self.call("bundle-import", data)
        state_file = self.state / "runs" / first["id"] / "state.json"
        receipt = self.state / "imports" / "line-count" / "1.json"
        def phase():
            return json.loads(receipt.read_bytes())
        self.assertEqual(phase()["phase"], "committed")
        # A committed receipt must not silently recreate missing state.
        state_file.unlink()
        self.assertEqual(self.call("bundle-import", data, ok=False)["error"], "bundle_run_missing")
        # Simulate interruption after the plan was published, before state.json.
        receipt.write_text(json.dumps(dict(phase(), phase="pending")), encoding="utf-8")
        recovered = self.call("bundle-import", data)
        self.assertEqual(recovered["id"], first["id"])
        self.assertTrue(state_file.is_file())
        self.assertEqual(phase()["phase"], "committed")
        self.assertFalse(self.call("bundle-import", data)["imported"])

    def test_visual_mandate_is_preserved_not_silently_adapted(self):
        for project_type in ("site", "graphics"):
            with self.subTest(project_type=project_type):
                bundle = dict(deepcopy(self.bundle), project_type=project_type)
                for stage in bundle["stages"]:
                    stage.update(artifacts=stage["scope"][:], visual_review=True)
                self.write(bundle)
                before = self.snapshot()
                self.assertEqual(self.call("bundle-preview", ok=False)["error"], "unsupported_bundle_check")
                self.assertEqual(self.snapshot(), before)
                # Same visual specification, no required manual review: supported.
                for stage in bundle["stages"]:
                    stage["visual_review"] = False
                self.write(bundle)
                result = self.call("bundle-preview")
                self.assertIn("Expected output: src/count.py", result["init"]["stages"][0]["tasks"])

    def test_revision_and_execution_bindings(self):
        for req in (dict(self.base, revision=True), dict(self.base, plan_id="../x"),
                    dict(self.base, execution=dict(model="demo -- extra")),
                    dict(self.base, execution=dict(model="demo", url="https://invalid"))):
            with self.subTest(req=req):
                self.assertIn("error", self.call("bundle-preview", req, ok=False))
        self.bundle["plan_id"] = "other"
        self.write(self.bundle)
        self.assertIn("error", self.call("bundle-preview", ok=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
