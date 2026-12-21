"""Offline end-to-end coverage of project planning. Each CLI call is a new process/chat."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECKOUT = Path(__file__).resolve().parents[1]
PLANNER = CHECKOUT / ".agents/skills/project-planner/scripts/planner.py"
RUNNER = CHECKOUT / ".agents/skills/orchestrator/scripts/orchestrator.py"
FIXTURE = CHECKOUT / "tests/fixtures/planbundle-v1.json"


class ProjectPlannerCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.repo = base / "one"
        self.other = base / "two"
        self.repo.mkdir()
        self.other.mkdir()
        self.probe = base / "guard"
        self.probe.mkdir()
        self.violations = base / "attempted-dispatch-or-network"
        # Watch the real entry points, not a mock planner. Record even an attempt
        # whose exception the caller catches. The orchestrator may inspect local Git.
        (self.probe / "sitecustomize.py").write_text(
            "import os, sys\n"
            "def guard(event, args):\n"
            "    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo') or "
            "(os.getenv('PLANNER_TEST_NO_SPAWN') == '1' and event in ('subprocess.Popen', 'os.system')):\n"
            "        with open(os.environ['PLANNER_TEST_MARKER'], 'a') as f: f.write(event+'\\n')\n"
            "        raise RuntimeError('network or dispatch is forbidden in planner tests')\n"
            "sys.addaudithook(guard)\n", encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() not in ("OPENROUTER_API_KEY", "OPENAI_API_KEY")}
        self.env.update(PYTHONUTF8="1", PYTHONPATH=str(self.probe),
                        PLANNER_TEST_MARKER=str(self.violations))

    def tearDown(self):
        self.assertFalse(self.violations.exists(), "Planner attempted network or process launch")

    def invoke(self, script, args, data=None, repo=None, ok=True):
        proc = subprocess.run(
            [sys.executable, "-B", str(script), *map(str, args)], cwd=repo or self.repo,
            env={**self.env, "PLANNER_TEST_NO_SPAWN": str(int(script == PLANNER))},
            input=b"" if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        try:
            result = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            self.fail(f"{args!r}: return code {proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}")
        if ok is not None:
            self.assertEqual(proc.returncode == 0, ok, (args, result, proc.stderr))
        if proc.returncode:
            self.assertIn("error", result, args)
        return result

    def cli(self, *args, **kwargs):
        return self.invoke(PLANNER, args, **kwargs)

    def runtime(self, cmd, data, **kwargs):
        return self.invoke(RUNNER, [cmd], data, **kwargs)

    def new(self, ident="demo", profile="software", repo=None):
        return self.cli("new", "--id", ident, "--profile", profile, "--title", "Tiny project", repo=repo)

    def payload(self, ident="demo", profile="software", rev=1, visual=False):
        b = json.loads(FIXTURE.read_bytes())
        b.update(plan_id=ident, project_type=profile, revision=rev)
        if profile != "software":
            b["goal"] = "Create a vector mark and use it in a landing page." if profile == "site" else "Deliver a vector mark and preview."
            b["requirements"] = [
                {"id": "mark", "text": "Deliver a scalable, editable SVG mark."},
                {"id": "preview", "text": "Provide the preview in context."}]
            artifact = "index.html" if profile == "site" else "preview.html"
            b["stages"] = [
                {"id":"art","title":"Create mark","tasks":["Create the approved mark."],"depends_on":[],
                 "requirement_ids":["mark"],"scope":["assets/mark.svg"],"artifacts":["assets/mark.svg"],
                 "visual_review":visual, "criteria":[{"id":"mark-quality","type":"review","evidence":"Check SVG viewBox and shape."}]},
                {"id":"page","title":"Build preview","tasks":["Reference assets/mark.svg in the preview."],
                 "depends_on":["art"],"requirement_ids":["preview"],"scope":[artifact],"artifacts":[artifact],
                 "visual_review":False, "criteria":[{"id":"visible","type":"review","evidence":"The preview references the approved asset."}]}]
            b["decisions"] = [{"id":"format","text":"Use SVG for the mark."}]
        decision = b["decisions"][0]
        return {"bundle": b, "decisions":[dict(decision, reason="PRIVATE_INTERVIEW_DETAIL", status="confirmed")]}

    def save(self, payload, repo=None, ok=True):
        ident = payload["bundle"]["plan_id"]
        generation = self.cli("show", "--id", ident, repo=repo)["generation"]
        return self.cli("save", "--id", ident, "--generation", generation,
                        data=payload, repo=repo, ok=ok)

    def approved(self, ident="demo", profile="software", visual=False):
        self.new(ident, profile)
        data = self.payload(ident, profile, visual=visual)
        self.save(data)
        review = self.cli("review", "--id", ident)
        self.cli("approve", "--id", ident, "--revision", review["revision"], "--sha256", review["sha256"])
        return data, review

    def frozen(self, ident="demo", rev=1):
        return self.repo / f".codex-orchestrator/planning/{ident}/{rev}/bundle.json"

    def test_software_review_approval_and_separate_explicit_import(self):
        self.new()
        self.assertEqual(self.cli("show")["plan_id"], "demo")
        data = self.payload()
        self.save(data)
        review = self.cli("review")
        self.assertEqual(review["bundle"], data["bundle"])
        digest = hashlib.sha256(json.dumps(data["bundle"], sort_keys=True, separators=(",",":"),
                                           ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(review["sha256"], digest)
        self.assertIn("Print the number", review["spec"])
        self.assertIn("review-count", review["plan"])
        self.assertFalse(self.frozen().exists())
        self.cli("handoff", ok=False)
        self.cli("approve", "--revision", 2, "--sha256", digest, ok=False)
        self.cli("approve", "--revision", 1, "--sha256", "0"*64, ok=False)
        self.assertFalse(self.frozen().exists())
        self.cli("approve", "--revision", 1, "--sha256", digest)
        self.assertEqual(json.loads(self.frozen().read_bytes()), data["bundle"])
        self.assertNotIn(b"PRIVATE_INTERVIEW_DETAIL", self.frozen().read_bytes())
        handoff = self.cli("handoff")
        self.assertEqual(handoff["sha256"], digest)
        self.assertEqual((self.frozen().parent / "SPEC.md").read_text(encoding="utf-8"), review["spec"])
        self.assertEqual((self.frozen().parent / "PLAN.md").read_text(encoding="utf-8"), review["plan"])
        self.assertFalse((self.repo / ".codex-orchestrator/runs").exists())
        req = {"plan_id":"demo","revision":1,"execution":{"provider":"openai","model":"offline-test"}}
        preview = self.runtime("bundle-preview", req)
        self.assertEqual(preview["sha256"], digest)
        self.assertFalse((self.repo / ".codex-orchestrator/runs").exists())
        self.runtime("bundle-import", req, ok=False)
        self.assertEqual(handoff["approval"], preview["content_approval"])
        no_route = self.runtime("bundle-import", dict(req, approval=handoff["approval"]), ok=False)
        self.assertEqual(no_route["error"], "bundle_approval_mismatch")
        self.assertFalse((self.repo / ".codex-orchestrator/imports").exists())
        result = self.runtime("bundle-import", dict(req, approval=preview["approval"]))
        self.assertTrue(result["imported"])
        state = json.loads((self.repo / ".codex-orchestrator/runs" / result["id"] / "state.json").read_bytes())
        self.assertEqual((state["status"], state["attempt"]), ("ready", 0))

    def test_unique_and_ambiguous_repo_scoped_draft(self):
        self.assertEqual(self.cli("show")["status"], "no_drafts")
        self.assertEqual(self.cli("list")["drafts"], [])
        self.assertFalse((self.repo / ".codex-orchestrator").exists())
        self.new("alpha")
        self.new("beta", repo=self.other)
        self.assertEqual(self.cli("show")["plan_id"], "alpha")
        self.assertEqual(self.cli("show", repo=self.other)["plan_id"], "beta")
        self.cli("show", "--id", "alpha", repo=self.other, ok=False)
        self.new("gamma")
        result = self.cli("show")
        self.assertEqual(result["status"], "selection_required")
        self.assertEqual({row["plan_id"] for row in result["drafts"]}, {"alpha", "gamma"})
        self.assertNotIn("beta", json.dumps(result))
        listed = json.dumps(self.cli("list"))
        self.assertIn("alpha", listed)
        self.assertIn("gamma", listed)
        self.assertNotIn("beta", listed)
        self.assertEqual(self.cli("show", "--id", "gamma")["plan_id"], "gamma")

    def test_concurrent_save_uses_generation_compare_and_swap(self):
        generation = self.new()["generation"]
        one, two = self.payload(), self.payload()
        one["bundle"]["goal"], two["bundle"]["goal"] = "First choice.", "Second choice."
        def save(data):
            return self.cli("save", "--generation", generation, data=data, ok=None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, (one,two)))
        self.assertEqual(sum("error" not in result for result in results), 1, results)
        self.cli("save", "--generation", generation, data=one, ok=False)
        chosen = self.cli("review")["bundle"]["goal"]
        self.assertIn(chosen, (one["bundle"]["goal"], two["bundle"]["goal"]))

    def test_review_blocks_incomplete_questions_and_open_decisions(self):
        self.new()
        self.cli("review", ok=False)
        data = self.payload()
        data["bundle"]["blocking_questions"] = ["Which format is approved?"]
        self.save(data)
        self.cli("review", ok=False)
        data["bundle"]["blocking_questions"] = []
        data["decisions"][0]["status"] = "open"
        self.save(data)
        self.cli("review", ok=False)
        self.assertFalse(self.frozen().exists())

    def test_approved_revisions_are_immutable_and_old_consent_is_stale(self):
        data, first = self.approved()
        original = self.frozen().read_bytes()
        gen = self.cli("show")["generation"]
        self.cli("revise", "--generation", gen)
        data["bundle"]["revision"] = 2
        data["bundle"]["goal"] += " Include a help screen."
        self.save(data)
        second = self.cli("review")
        self.assertEqual(second["revision"], 2)
        self.assertNotEqual(second["sha256"], first["sha256"])
        self.cli("approve", "--revision", 2, "--sha256", first["sha256"], ok=False)
        self.assertFalse(self.frozen(rev=2).exists())
        self.cli("approve", "--revision", 2, "--sha256", second["sha256"])
        self.assertEqual(self.frozen().read_bytes(), original)
        self.assertEqual(json.loads(self.frozen(rev=2).read_bytes()), data["bundle"])
        self.cli("handoff", "--revision", 1)

    def test_review_token_invalidated_on_edit_before_approval(self):
        self.new()
        data = self.payload()
        self.save(data)
        old = self.cli("review")
        data["bundle"]["goal"] = "Read a file instead."
        self.save(data)
        self.cli("approve", "--revision", 1, "--sha256", old["sha256"], ok=False)
        self.assertFalse(self.frozen().exists())
        current = self.cli("review")
        self.assertNotEqual(old["sha256"], current["sha256"])
        self.cli("approve", "--revision", 1, "--sha256", current["sha256"])
        self.assertEqual(self.cli("handoff")["sha256"], current["sha256"])

    def test_handoff_refuses_damaged_projection_and_swapped_snapshot(self):
        data, _ = self.approved()
        projection = self.frozen().parent / "SPEC.md"
        original = projection.read_bytes()
        projection.write_bytes(b"An inconsistent projection")
        self.cli("handoff", ok=False)
        projection.write_bytes(original)
        self.cli("handoff")

        # Restore a different project's internally consistent set of snapshot
        # files with the same plan ID and revision. It is not the revision this
        # project's user approved, even though its own receipt matches.
        self.new(repo=self.other)
        data["bundle"]["goal"] = "Different project, different approved scope."
        self.save(data, repo=self.other)
        other = self.cli("review", repo=self.other)
        self.cli("approve", "--revision", 1, "--sha256", other["sha256"], repo=self.other)
        alternate = self.other / ".codex-orchestrator/planning/demo/1"
        for other_file in alternate.iterdir():
            (self.frozen().parent / other_file.name).write_bytes(other_file.read_bytes())
        self.cli("handoff", ok=False)
        self.assertFalse((self.repo / ".codex-orchestrator/runs").exists())

    def test_visual_profiles_preserve_mandatory_review_and_artifact_dependencies(self):
        for profile in ("site", "graphics"):
            with self.subTest(profile=profile):
                data, _ = self.approved(profile, profile, visual=True)
                b = json.loads(self.frozen(profile).read_bytes())
                self.assertEqual(b["stages"], data["bundle"]["stages"])
                self.assertEqual(b["stages"][1]["depends_on"], ["art"])
                self.assertIn("assets/mark.svg", b["stages"][1]["tasks"][0])
                self.assertTrue(b["stages"][0]["visual_review"])
                req = {"plan_id":profile,"revision":1,"execution":{"provider":"openai","model":"offline-test"}}
                self.assertEqual(self.runtime("bundle-preview", req, ok=False)["error"], "unsupported_bundle_check")
                self.assertFalse((self.repo / ".codex-orchestrator/runs").exists())

    def test_portable_paths_do_not_escape_or_write_through_link(self):
        self.cli("new", "--id", "../two", "--profile", "site", "--title", "Bad ID", ok=False)
        self.new()
        data = self.payload()
        data["bundle"]["stages"][0]["scope"] = ["../outside.py"]
        # A draft may retain incomplete inputs; it must never become approved.
        saved = self.save(data, ok=None)
        if "error" not in saved:
            self.cli("review", ok=False)
        self.assertFalse(self.frozen().exists())
        self.assertEqual(list(self.other.iterdir()), [])
        link = self.other / ".codex-orchestrator"
        outside = self.repo / "outside"
        outside.mkdir()
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("directory symlinks unavailable")
            mk = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                capture_output=True, timeout=10)
            if mk.returncode:
                self.skipTest("directory junction unavailable")
        self.cli("new", "--id", "unsafe", "--profile", "software", "--title", "Unsafe", repo=self.other, ok=False)
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
