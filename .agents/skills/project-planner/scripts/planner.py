"""Local interview drafts and exact-revision approval; never launches an executor."""
import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

# Resolve the shipped sibling dependency, not a module from the target project.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "orchestrator" / "scripts"))
import planbundle as bundle_api
import workspace as ws
from provider import Failure, KEY

DRAFTS = ws.STATE + "/planner-drafts"
PROFILES = ("software", "site", "graphics")
LIMIT = bundle_api.MAX_BYTES
STATE_LIMIT = 2 * LIMIT


def fail(code):
    raise Failure(code)


def encode(value):
    return bundle_api.canonical(value)


def bounded(raw, n):
    if len(raw) > n:
        fail("planner_input_too_large")
    return raw


def decode(raw):
    obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=bundle_api._pairs,
                     parse_float=bundle_api._bad_number, parse_constant=bundle_api._bad_number)
    return obj


def read(path, size=STATE_LIMIT):
    with path.open("rb") as stream:
        return decode(bounded(stream.read(size + 1), size))


def safe(value):
    raw = encode(value)
    if any(secret and secret.encode("utf-8") in raw
           for secret in (os.environ.get(KEY, ""), os.environ.get("OPENROUTER_MANAGEMENT_KEY", ""))):
        fail("secret_in_input")
    return raw


def triplet(b):
    return {"plan_id": b["plan_id"], "revision": b["revision"],
            "sha256": hashlib.sha256(encode(b)).hexdigest()}


def projections(b):
    spec = ["# Project specification", "", b["goal"], "", "## Out of scope"]
    spec.extend("- " + t for t in b["out_of_scope"])
    for label, field in (("Requirements", "requirements"), ("Decisions", "decisions")):
        spec += ["", "## " + label]
        spec.extend(f"- [{v['id']}] {v['text']}" for v in b[field])
    plan = ["# Execution plan", "", f"Profile: {b['project_type']}"]
    for s in b["stages"]:
        plan += ["", f"## {s['id']}: {s['title']}",
                 "Depends on: " + ", ".join(s["depends_on"]),
                 "Requirements: " + ", ".join(s["requirement_ids"]),
                 "Scope: " + ", ".join(s["scope"])]
        plan += ["- " + t for t in s["tasks"]]
        for c in s["criteria"]:
            rule = c["type"] + ("/" + c["kind"] if "kind" in c else "")
            plan.append(f"- Acceptance [{c['id']}, {rule}]: {c['evidence']}")
        if "artifacts" in s:
            plan.append("Artifacts: " + ", ".join(s["artifacts"]))
        if "visual_review" in s:
            plan.append("Visual review required: " + ("yes" if s["visual_review"] else "no"))
    return {"spec": "\n".join(spec) + "\n", "plan": "\n".join(plan) + "\n"}


def draft_path(root, pid):
    return ws.child(root, f"{DRAFTS}/{bundle_api.identifier(pid)}.json")


def load_draft(root, pid):
    try:
        d = read(draft_path(root, pid))
    except FileNotFoundError:
        fail("draft_not_found")
    if (not isinstance(d, dict) or d.get("plan_id") != pid
            or d.get("status") not in ("draft", "reviewed", "approved")
            or type(d.get("generation")) is not int or d["generation"] < 1
            or type(d.get("revision")) is not int or d["revision"] < 1
            or d.get("profile") not in PROFILES):
        fail("invalid_draft")
    return d


def write(root, d):
    ws.atomic(draft_path(root, d["plan_id"]), bounded(safe(d), STATE_LIMIT))


def summary(d):
    return {k: d[k] for k in ("plan_id", "title", "profile", "revision", "generation", "status")}


def listing(root):
    folder = ws.child(root, DRAFTS)
    if not folder.exists():
        return []
    return [summary(load_draft(root, f.stem)) for f in sorted(folder.glob("*.json"))]


def save_input(root, d, data):
    bundle_api.object_fields(data, ("bundle", "decisions"))
    b = data["bundle"]
    fields = ("schema_version", "plan_id", "revision", "project_type", "goal", "out_of_scope",
              "requirements", "decisions", "blocking_questions", "stages")
    bundle_api.object_fields(b, fields)
    if (type(b["schema_version"]) is not int or b["schema_version"] != 1
            or type(b["revision"]) is not int or b["revision"] != d["revision"]
            or b["plan_id"] != d["plan_id"] or b["project_type"] != d["profile"]):
        fail("draft_identity_mismatch")
    for f in ("out_of_scope", "requirements", "decisions", "blocking_questions", "stages"):
        bundle_api.array(b[f])
    bundle_api.prose(b["goal"])
    ids = []
    for item in bundle_api.array(data["decisions"]):
        bundle_api.object_fields(item, ("id", "text", "reason", "status"))
        ids.append(bundle_api.identifier(item["id"]))
        bundle_api.prose(item["text"])
        bundle_api.prose(item["reason"])
        if item["status"] not in ("confirmed", "assumption", "open"):
            fail("invalid_decision_state")
    bundle_api.unique(ids)
    # Drafts may be incomplete, but never accept linked/escaping declared paths.
    for stage in b["stages"]:
        if not isinstance(stage, dict):
            fail("invalid_draft")
        for field in ("scope", "artifacts"):
            for name in bundle_api.array(stage.get(field, [])):
                bundle_api._within_project(root, name, subtree_allowed=field == "scope")
    bounded(safe(data), LIMIT)


def approved_files(b, receipt):
    md = projections(b)
    return {"bundle.json": encode(b), "approval.json": encode(receipt),
            "SPEC.md": md["spec"].encode(), "PLAN.md": md["plan"].encode()}


def verify_publication(root, pid, rev, expected=None):
    ref = bundle_api.reference(pid, rev)
    folder = ref.rsplit("/", 1)[0]
    b, sha = bundle_api.load(root, pid, rev)
    receipt = {"plan_id": pid, "revision": rev, "sha256": sha}
    if expected is not None and receipt != expected:
        fail("approved_revision_changed")
    files = approved_files(b, receipt)
    for name, content in files.items():
        path = ws.child(root, folder + "/" + name)
        try:
            with path.open("rb") as f:
                if f.read(len(content) + 1) != content:
                    fail("approved_revision_changed")
        except FileNotFoundError:
            fail("approval_missing")
    return {"status": "approved", **receipt, "bundle_path": ref, "approval": receipt}


def publish(root, b):
    # Publish all four files together. No half-written revision at the location
    # consumed by bundle-import, including if this process is interrupted.
    rec = triplet(b)
    pid, rev = b["plan_id"], b["revision"]
    folder = bundle_api.reference(pid, rev).rsplit("/", 1)[0]
    target = ws.child(root, folder)
    if not target.exists():
        parent = ws.child(root, folder.rsplit("/", 1)[0])
        parent.mkdir(parents=True, exist_ok=True)
        temp = ws.child(root, folder.rsplit("/", 1)[0] + "/.pending-" + uuid.uuid4().hex)
        temp.mkdir()
        files = approved_files(b, rec)
        try:
            for name, content in files.items():
                with (temp / name).open("xb") as f:
                    f.write(content)
            temp.rename(target)
        finally:
            if temp.exists():
                for name in files:
                    (temp / name).unlink(missing_ok=True)
                temp.rmdir()
    return verify_publication(root, pid, rev, rec)


def handle(root, args, data=None):
    action = args.action
    with ws.lock(root) if action not in ("list", "show", "handoff") else nullcontext():
        if action == "new":
            pid = bundle_api.identifier(args.id or "plan-" + uuid.uuid4().hex[:12])
            bundle_api.prose(args.title)
            if draft_path(root, pid).exists() or ws.child(root, f"{ws.STATE}/planning/{pid}").exists():
                fail("plan_id_in_use")
            d = {"plan_id": pid, "revision": 1, "generation": 1, "status": "draft",
                 "profile": args.profile, "title": args.title, "decisions": [], "approvals": {},
                 "bundle": {"schema_version": 1, "plan_id": pid, "revision": 1,
                            "project_type": args.profile, "goal": args.title,
                            "out_of_scope": [], "requirements": [], "decisions": [],
                            "blocking_questions": [], "stages": []}}
            write(root, d)
            return d
        if action == "list" or not args.id:
            rows = listing(root)
            if action == "list":
                return {"drafts": rows}
            if len(rows) != 1:
                return {"status": "selection_required" if rows else "no_drafts", "drafts": rows}
            pid = rows[0]["plan_id"]
        else:
            pid = bundle_api.identifier(args.id)
        d = load_draft(root, pid)
        b = d["bundle"]
        if action == "show":
            return d
        if action == "handoff":
            revision = args.revision if args.revision is not None else d["revision"]
            recorded = d["approvals"].get(str(revision))
            if recorded is None:
                fail("approval_missing")
            return verify_publication(root, pid, revision, {"plan_id": pid, "revision": revision, "sha256": recorded})
        if action in ("save", "revise") and args.generation != d["generation"]:
            fail("stale_draft")
        if action == "revise":
            if d["status"] != "approved":
                fail("approval_required")
            verify_publication(root, pid, d["revision"], d["review"])
            d["revision"] += 1
            bundle_api.reference(pid, d["revision"])
            d["bundle"]["revision"] = d["revision"]
            d.pop("review", None)
            d["status"] = "draft"
        elif action == "save":
            if d["status"] == "approved" or ws.child(root, bundle_api.reference(pid, d["revision"])).exists():
                fail("revision_frozen")
            save_input(root, d, data)
            d.update(data)
            d.pop("review", None)
            d["status"] = "draft"
        elif action in ("review", "approve"):
            if any(item["status"] == "open" for item in d["decisions"]):
                fail("open_decision")
            bundle_api.validate(root, b)
            rec = triplet(b)
            if action == "review":
                if d["status"] == "approved":
                    if d["approvals"].get(str(b["revision"])) != rec["sha256"]:
                        fail("approved_revision_changed")
                    verify_publication(root, pid, b["revision"], rec)
                if d.get("review") != rec or d["status"] == "draft":
                    d.update(review=rec, status="reviewed", generation=d["generation"] + 1)
                    write(root, d)
                return {**summary(d), **rec, "bundle": b, **projections(b)}
            if (d["status"] not in ("reviewed", "approved") or d.get("review") != rec
                    or type(args.revision) is not int or args.revision != b["revision"]
                    or not re.fullmatch(r"[a-f0-9]{64}", args.sha256) or args.sha256 != rec["sha256"]):
                fail("stale_or_missing_review")
            pub = publish(root, b)
            if d["status"] != "approved":
                d["approvals"][str(b["revision"])] = rec["sha256"]
                d.update(status="approved", generation=d["generation"] + 1)
                write(root, d)
            return {**summary(d), **pub}
        else:
            fail("unknown_action")
        d["generation"] += 1
        write(root, d)
        return summary(d)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("new", "list", "show", "save", "review", "approve", "revise", "handoff"):
        cmd = commands.add_parser(name)
        if name != "list":
            cmd.add_argument("--id", help="plan ID (optional for a unique draft)")
        if name == "new":
            cmd.add_argument("--profile", required=True, choices=PROFILES)
            cmd.add_argument("--title", required=True)
        if name in ("save", "revise"):
            cmd.add_argument("--generation", required=True, type=int)
        if name in ("approve", "handoff"):
            cmd.add_argument("--revision", required=name == "approve", type=int)
        if name == "approve":
            cmd.add_argument("--sha256", required=True)
    a = parser.parse_args()
    try:
        data = decode(bounded(sys.stdin.buffer.read(LIMIT + 1), LIMIT)) if a.action == "save" else None
        result = handle(Path.cwd(), a, data)
        safe(result)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Failure as err:
        print(json.dumps({"error": err.code, "detail": err.detail}, ensure_ascii=False))
    except (OSError, ValueError, UnicodeError, RecursionError, KeyError, TypeError, AttributeError) as err:
        print(json.dumps({"error": type(err).__name__}))
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
