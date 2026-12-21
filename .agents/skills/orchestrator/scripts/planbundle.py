"""Read and adapt a repository-local PlanBundle v1 without writes or provider calls."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re

from provider import Failure, KEY
import workspace as ws

MAX_BYTES = 1024 * 1024
MAX_ITEMS = 512
_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+~-]{0,255}\Z")


def reject(code="invalid_bundle", detail=""):
    raise Failure(code, detail)


def identifier(value, code="invalid_bundle"):
    if (not isinstance(value, str) or not _ID.fullmatch(value)
            or PureWindowsPath(value).is_reserved()):
        reject(code, "identifier")
    return value


def reference(plan_id, revision):
    identifier(plan_id, "invalid_bundle_reference")
    if type(revision) is not int or not 1 <= revision <= 2147483647:
        reject("invalid_bundle_reference", "revision")
    return f"{ws.STATE}/planning/{plan_id}/{revision}/bundle.json"


def object_fields(value, required, optional=()):
    if (not isinstance(value, dict) or set(required) - value.keys()
            or value.keys() - set(required) - set(optional)):
        reject(detail="fields")
    return value


def array(value, nonempty=False):
    if (not isinstance(value, list) or len(value) > MAX_ITEMS or (nonempty and not value)):
        reject(detail="array")
    return value


def prose(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 16000
            or any(ord(c) < 32 and c not in "\r\n\t" for c in value)):
        reject(detail="text")
    return value


def unique(values, code="invalid_bundle"):
    if len(set(values)) != len(values):
        reject(code, "duplicate_id")
    return values


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            reject(detail="duplicate_key")
        result[key] = value
    return result


def _bad_number(_):
    reject(detail="number")


def canonical(bundle):
    try:
        # ASCII/non-ASCII escape style and property order in the input are irrelevant.
        return json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError, UnicodeError, TypeError):
        reject(detail="encoding")


def load(root, plan_id, revision):
    path = ws.child(root, reference(plan_id, revision))
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        reject("bundle_not_found")
    if len(raw) > MAX_BYTES:
        reject(detail="too_large")
    try:
        bundle = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                            parse_float=_bad_number, parse_constant=_bad_number)
    except (ValueError, UnicodeError, RecursionError):
        reject(detail="json")
    if not isinstance(bundle, dict) or bundle.get("plan_id") != plan_id or (
            type(bundle.get("revision")) is not int or bundle["revision"] != revision):
        reject("invalid_bundle_reference")
    validate(root, bundle)
    encoded = canonical(bundle)
    secret = os.environ.get(KEY, "")
    if secret and secret.encode("utf-8") in encoded:
        reject("secret_in_input")
    return bundle, hashlib.sha256(encoded).hexdigest()


def _within_project(root, value, *, subtree_allowed=True):
    if not isinstance(value, str) or len(value) > 1024:
        reject("invalid_bundle_path")
    subtree = value.endswith("/")
    path = value[:-1] if subtree else value
    # Deliberately portable: no drive/UNC names, ntfs streams, wildcards, controls
    # or Windows device names (even if preview is running on Linux).
    if ((subtree and not subtree_allowed) or not path or not ws.eligible(path)
            or any(c in '<>:"\\|?*' or ord(c) < 32 for c in path)
            or any(not p or p in (".", "..") or p.endswith((" ", "."))
                   or PureWindowsPath(p).is_reserved() for p in path.split("/"))):
        reject("invalid_bundle_path")
    candidate = ws.child(root, path)
    for parent in candidate.parents:
        if parent == root:
            break
        if parent.exists() and not parent.is_dir():
            reject("invalid_bundle_path")
    if candidate.exists() and candidate.is_dir() != subtree:
        reject("invalid_bundle_path")
    return candidate


def _check_subtree(root, start):
    # A directory grant must not silently include a linked directory, junction,
    # hard-linked file, special file or portable alias. Do not follow links.
    count = 0
    def failure(exc):
        raise Failure("invalid_bundle_path", "unreadable_subtree") from exc
    for parent, directories, files in os.walk(start, followlinks=False, onerror=failure):
        for name in directories + files:
            count += 1
            if count > 100000:
                reject("invalid_bundle_path", "subtree_too_large")
            rel = (Path(parent) / name).relative_to(root).as_posix()
            child = ws.child(root, rel)
            if not child.exists() or not (child.is_file() or child.is_dir()):
                reject("invalid_bundle_path")


def validate(root, b):
    object_fields(b, ("schema_version", "plan_id", "revision", "project_type", "goal",
                      "out_of_scope", "requirements", "decisions", "blocking_questions", "stages"))
    if type(b["schema_version"]) is not int or b["schema_version"] != 1:
        reject("unsupported_bundle_version")
    reference(b["plan_id"], b["revision"])
    if b["project_type"] not in ("software", "site", "graphics"):
        reject(detail="project_type")
    prose(b["goal"])
    for field in ("out_of_scope", "blocking_questions"):
        for t in array(b[field]):
            prose(t)
    for field in ("requirements", "decisions"):
        ids = []
        for obj in array(b[field], nonempty=field == "requirements"):
            object_fields(obj, ("id", "text"))
            ids.append(identifier(obj["id"]))
            prose(obj["text"])
        unique(ids)
    if b["blocking_questions"]:
        reject("bundle_blocked")
    reqs = {obj["id"] for obj in b["requirements"]}
    seen, covered, checks, checked_scopes = set(), set(), set(), set()
    for s in array(b["stages"], True):
        object_fields(s, ("id", "title", "tasks", "depends_on", "requirement_ids", "scope", "criteria"),
                      ("artifacts", "visual_review"))
        sid = identifier(s["id"])
        if sid in seen:
            reject(detail="duplicate_stage")
        prose(s["title"])
        for t in array(s["tasks"], True):
            prose(t)
        deps = unique([identifier(x) for x in array(s["depends_on"])], "invalid_bundle_dependency")
        if not set(deps) <= seen:
            reject("invalid_bundle_dependency", sid)
        seen.add(sid)
        refs = unique([identifier(x) for x in array(s["requirement_ids"], True)])
        if not set(refs) <= reqs:
            reject(detail="unknown_requirement")
        covered.update(refs)
        for relative in array(s["scope"], True):
            path = _within_project(root, relative)
            if relative.endswith("/") and relative not in checked_scopes and path.is_dir():
                _check_subtree(root, path)
                checked_scopes.add(relative)
        unique([name.casefold() for name in s["scope"]], "invalid_bundle_path")
        visual = b["project_type"] in ("site", "graphics")
        if (visual and ("artifacts" not in s or "visual_review" not in s)
                or "visual_review" in s and type(s["visual_review"]) is not bool):
            reject(detail="visual_metadata")
        artifacts = array(s.get("artifacts", []), visual)
        for name in artifacts:
            _within_project(root, name, subtree_allowed=False)
            if not ws.matches(name, s["scope"]):
                reject("invalid_bundle_path", "artifact_outside_scope")
        unique([name.casefold() for name in artifacts], "invalid_bundle_path")
        for c in array(s["criteria"], True):
            object_fields(c, ("id", "type", "evidence"), ("kind",))
            cid = identifier(c["id"])
            if cid in checks:
                reject(detail="duplicate_criterion")
            checks.add(cid)
            if c["type"] not in ("review", "automatic", "manual", "artifact", "approval"):
                reject(detail="criterion_type")
            prose(c["evidence"])
            if (c["type"] == "automatic" and c.get("kind") not in ("build", "tests", "other")
                    or c["type"] != "automatic" and "kind" in c):
                reject(detail="criterion_kind")
    if covered != reqs:
        reject("uncovered_bundle_requirement")
    return b


def _execution(e):
    allowed = {"model", "provider", "effort", "endpoint", "iterations", "reserve_usd", "budget_interval"}
    if not isinstance(e, dict) or not e.get("model") or e.keys() - allowed:
        reject("invalid_bundle_execution")
    if e.get("provider", "openai") not in ("openai", "openrouter"):
        reject("invalid_bundle_execution", "provider")
    options = []
    for key in sorted(e):
        v = e[key]
        if key in ("iterations", "budget_interval"):
            if type(v) is not int or v < 0:
                reject("invalid_bundle_execution", key)
            v = str(v)
        if key == "reserve_usd":
            if not isinstance(v, str) or not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)", v) or len(v) > 64:
                reject("invalid_bundle_execution", key)
        elif not isinstance(v, str) or not _TOKEN.fullmatch(v):
            reject("invalid_bundle_execution", key)
        options.append(f"{key}={v}")
    return " ".join(options)


def adapt(root, bundle, execution):
    b = validate(root, bundle)
    prefix = _execution(execution)
    provider = execution.get("provider", "openai")
    reqs = {r["id"]: r["text"] for r in b["requirements"]}
    stages = []
    expanded_size = 0
    for s in b["stages"]:
        if s.get("visual_review"):
            reject("unsupported_bundle_check", "visual_review")
        tasks = [f"{s['title']}: {s['tasks'][0]}", *s["tasks"][1:]]
        tasks += [f"Requirement [{r}]: {reqs[r]}" for r in s["requirement_ids"]]
        tasks += [f"Expected output: {name}" for name in s.get("artifacts", [])]
        stage = {"bundle_stage_id": s["id"], "scope": list(s["scope"]), "tasks": tasks}
        for c in s["criteria"]:
            kind, cid = c["type"], c["id"]
            if kind == "automatic" and provider == "openrouter":
                stage.setdefault("required_checks", {})[cid] = c["kind"]
            elif kind != "review":
                reject("unsupported_bundle_check", cid)
            tasks.append(f"Acceptance evidence [{cid}, {kind}]: {c['evidence']}")
        # Preserve globally approved constraints for the host and executor without
        # forwarding the interview, other stages, open questions, or private drafts.
        context = [*(f"Out of scope: {x}" for x in b["out_of_scope"]),
                   *(f"Decision [{x['id']}]: {x['text']}" for x in b["decisions"])]
        if context:
            tasks[0] += "\nProject constraints:\n" + "\n".join(context)
        expanded_size += len(canonical(stage))
        if expanded_size > 2 * MAX_BYTES:
            reject(detail="expanded_stages_too_large")
        stages.append(stage)
    return {"command": f"$orchestrator {prefix} -- {b['goal']}", "stages": stages}
