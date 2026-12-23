"""Snapshots of regular project files, review and guarded application."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time

from provider import Failure, KEY

STATE = ".codex-orchestrator"
LOCK_OWNER = STATE + "/lock.json"
CACHES = {".pytest_cache", ".ruff_cache", ".mypy_cache", "__pycache__"}
ARTIFACT_DIRS = {".pio", "node_modules", ".venv", "target"}
NAME_ONLY_DIRS = {".git", ".agents", ".codex"}
MAX_IGNORED_WRITES = 50
SKIP = CACHES | ARTIFACT_DIRS | NAME_ONLY_DIRS | {STATE, STATE + ".lock", ".ssh", ".aws",
        "build", "dist", "agents.md", "agents.override.md", ".npmrc", ".netrc", ".pypirc", ".gnupg"}
PRIVATE = (".env*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
           "credentials*", "secrets*", "*.jks", ".git*config", "auth.json")
_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in (*"123456789", "¹", "²", "³")),
})


def is_reserved(part):
    isreserved = getattr(os.path, "isreserved", None)
    if callable(isreserved):
        return isreserved(part)
    if part in (".", ".."):
        return False
    if part.endswith((".", " ")) or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in part):
        return True
    return part.partition(".")[0].rstrip(" ").upper() in _RESERVED_NAMES


def child(root, name):
    path = root
    for part in name.split("/"):
        if (part in ("", ".", "..") or "\\" in part or ":" in part
                or part.rstrip(" .") != part or is_reserved(part)):
            raise Failure("unsafe_path")
        path /= part
        try:
            meta = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 1024:
            raise Failure("unsafe_link")
        if not (stat.S_ISDIR(meta.st_mode) or stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1):
            raise Failure("unsafe_file")
    return path


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save(path, data):
    atomic(path, json.dumps(data, ensure_ascii=False, indent=2).encode())


def lock_owner(root):
    try:
        raw = json.loads(child(root, LOCK_OWNER).read_bytes())
    except (OSError, ValueError, Failure):
        return None
    if not isinstance(raw, dict):
        return None
    pid, started_at = raw.get("pid"), raw.get("started_at")
    if type(pid) is not int or not 0 < pid < 2**31 or not isinstance(started_at, str) or not started_at:
        return None
    return dict(pid=pid, started_at=started_at)


@contextmanager
def lock(root):
    path = child(root, STATE + ".lock")
    try:
        path.mkdir()
    except FileExistsError:
        owner = lock_owner(root)
        raise Failure("project_busy", owner if owner is not None else "") from None
    owner_path = child(root, LOCK_OWNER)
    wrote_owner = False
    try:
        save(owner_path, dict(pid=os.getpid(), started_at=datetime.now(timezone.utc).isoformat()))
        wrote_owner = True
    except BaseException:
        path.rmdir()
        raise
    try:
        yield
    finally:
        try:
            if wrote_owner:
                for attempt in range(20):
                    try:
                        owner_path.unlink(missing_ok=True)
                        break
                    except PermissionError:
                        if attempt == 19:
                            break
                        time.sleep(0.01)
        finally:
            path.rmdir()


def eligible(name):
    for part in name.lower().split("/"):
        if part in SKIP or any(fnmatch.fnmatchcase(part, pat) for pat in PRIVATE):
            return False
    return True


def is_private(name):
    return any(any(fnmatch.fnmatchcase(part, pat) for pat in PRIVATE) for part in name.lower().split("/"))


def is_artifact_dir(name):
    return any(part in ARTIFACT_DIRS for part in name.lower().split("/"))


def is_name_only(name):
    return any(part in NAME_ONLY_DIRS for part in name.lower().split("/"))


def is_cache(name):
    if is_private(name):
        return False
    return any(part in CACHES for part in name.lower().split("/"))


def _is_link(meta):
    return stat.S_ISLNK(meta.st_mode) or bool(getattr(meta, "st_file_attributes", 0) & 1024)


def _has_link_component(root, name):
    path = root
    for part in name.split("/"):
        path /= part
        try:
            if _is_link(path.lstat()):
                return True
        except (FileNotFoundError, NotADirectoryError):
            return False
    return False


def summarize_ignored_writes(names, limit=MAX_IGNORED_WRITES):
    """Fold cache, artifact, and tool directories and cap the list size."""
    fold_dirs = CACHES | ARTIFACT_DIRS | NAME_ONLY_DIRS
    folded = set()
    for name in names:
        parts = name.split("/")
        target = name
        for i, part in enumerate(parts):
            if part.lower() in fold_dirs:
                target = "/".join(parts[:i + 1]) + "/"
                break
        folded.add(target)
    ordered = sorted(folded)
    result = dict(ignored_writes=ordered[:limit], ignored_writes_total=len(names))
    if len(ordered) > limit:
        result["ignored_writes_truncated"] = True
    return result


def excluded_writes(root):
    """Find excluded file entries under root without following links or reading protected bytes."""
    found = {}
    for base, dirs, names in os.walk(root, followlinks=False):
        base_path = Path(base)
        kept = []
        for name in dirs:
            path = base_path / name
            rel = path.relative_to(root).as_posix()
            try:
                meta = path.lstat()
            except OSError:
                continue
            if _is_link(meta):
                if not eligible(rel):
                    found[rel] = ("link",)
                continue
            kept.append(name)
        dirs[:] = kept
        for name in names:
            path = base_path / name
            rel = path.relative_to(root).as_posix()
            if eligible(rel):
                continue
            try:
                meta = path.lstat()
            except OSError:
                continue
            if _is_link(meta):
                found[rel] = ("link",)
            elif is_name_only(rel):
                found[rel] = ("name_only",)
            else:
                found[rel] = (meta.st_mtime_ns, meta.st_size)
    return dict(sorted(found.items()))


def preserve_excluded(sandbox, target, scope, names, project_root=None, excluded_meta=None):
    """Save in-scope non-cache, non-artifact excluded files separately after checking them for the API key."""
    prelim = []
    for name in sorted(names):
        if not matches(name, scope):
            continue
        if is_cache(name) or is_name_only(name) or is_artifact_dir(name):
            continue
        if excluded_meta is not None and excluded_meta.get(name) in (("link",), ("name_only",)):
            continue
        if _has_link_component(sandbox, name):
            continue
        prelim.append(name)
    if not prelim:
        return []
    non_private = [name for name in prelim if not is_private(name)]
    ignored = git_ignored(project_root, non_private) if non_private else set()
    candidates = [name for name in prelim if name not in ignored]
    if not candidates:
        return []
    secret = os.environ.get(KEY, "").encode()
    payloads = []
    for name in candidates:
        src = child(sandbox, name)
        if not src.is_file():
            continue
        data = src.read_bytes()
        if secret and secret in data:
            raise Failure("secret_in_workspace")
        payloads.append((name, src, data))
    if not payloads:
        return []
    target.mkdir(parents=True, exist_ok=True)
    preserved = []
    for name, src, data in payloads:
        dst = child(target, name)
        atomic(dst, data)
        shutil.copymode(src, dst)
        preserved.append(name)
    return preserved


def git_ignored(root, paths):
    """Return paths ignored by the source Git project's rules."""
    if not root or not paths or not (root / ".git").exists():
        return set()
    safe = [name for name in sorted(set(paths)) if not _has_link_component(root, name)]
    if not safe:
        return set()
    payload = b"".join(name.encode("utf-8") + b"\0" for name in safe)
    result = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-z", "--stdin"],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env())
    if result.returncode == 1:
        return set()
    if result.returncode != 0:
        raise Failure("git_ignore_failed")
    return {raw.decode("utf-8") for raw in result.stdout.split(b"\0") if raw}


def git_env():
    return {k: v for k, v in os.environ.items() if k.upper() != KEY}


def files(root, project=False):
    if project and (root / ".git").exists():
        data = subprocess.check_output(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            stderr=subprocess.DEVNULL, env=git_env())
        for raw in set(data.split(b"\0")) - {b""}:
            name = raw.decode()
            if eligible(name) and child(root, name).is_file():
                yield name
        return
    for base, dirs, names in os.walk(root):
        for name in dirs + names:
            rel = (Path(base) / name).relative_to(root).as_posix()
            if not eligible(rel):
                if name in dirs:
                    dirs.remove(name)
            else:
                child(root, rel)
                if name in names:
                    yield rel


def fingerprint(path):
    if not path.exists():
        return None
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() + ":" + str(stat.S_IMODE(path.stat().st_mode))


def index(root):
    if not root.is_dir() or root.resolve() != root.absolute():
        raise Failure("unsafe_snapshot")
    return {f: fingerprint(root / f) for f in files(root)}


def matches(name, scope):
    return any(name == s or (s.endswith("/") and name.startswith(s)) for s in scope)


def copy(source, target, project=False, include=None, exclude=None):
    if not source.is_dir() or source.resolve() != source.absolute() or target.exists() and any(target.iterdir()):
        raise Failure("unsafe_snapshot")
    target.mkdir(parents=True, exist_ok=True)
    secret = os.environ.get(KEY, "").encode()
    for name in files(source, project):
        if include is not None and not matches(name, include):
            continue
        if exclude is not None and name in exclude:
            continue
        src, dst = source / name, child(target, name)
        if secret and secret in src.read_bytes():
            raise Failure("secret_in_workspace")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def diff(folder, work_name="work", project_root=None, ignored=None):
    if ignored is None and project_root is not None and (project_root / ".git").exists():
        base_dir, work_dir = folder / "base", folder / work_name
        if base_dir.is_dir() and work_dir.is_dir():
            before = set(files(base_dir))
            new_files = [f for f in files(work_dir) if f not in before]
            ignored = git_ignored(project_root, new_files)
    # Older snapshots and independent checks may contain ignored caches or build artifacts.
    has_cache = False
    if not ignored:
        for side in ("base", work_name):
            for _, dirs, names in os.walk(folder / side):
                if any(name.lower() in CACHES for name in dirs + names):
                    has_cache = True
                    break
            if has_cache:
                break
    if has_cache or ignored:
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp).resolve()
            for part in ("base", work_name):
                copy(folder / part, clean / part, exclude=ignored if part == work_name else None)
            return git_diff(clean, work_name)
    return git_diff(folder, work_name)


def git_diff(folder, work_name):
    result = subprocess.run(["git", "diff", "--no-index", "--no-ext-diff", "--no-textconv",
                             "--no-color", "--", "base", work_name], cwd=folder,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env())
    if result.returncode not in (0, 1):
        raise Failure("diff_failed")
    return result.stdout


def changes(folder, scope, work_name="work", project_root=None):
    base, work = (child(folder, name) for name in ("base", work_name))
    if not base.is_dir() or not work.is_dir():
        raise Failure("no_snapshot")
    return snapshot_changes(folder, scope, index(base), index(work), work_name, project_root=project_root)


def snapshot_changes(folder, scope, before, after, work_name="work", project_root=None):
    new_files = [f for f in after if f not in before]
    ignored = sorted(git_ignored(project_root, new_files))
    ignored_set = set(ignored)
    filtered_after = {f: h for f, h in after.items() if f not in ignored_set}
    paths = sorted(f for f in before.keys() | filtered_after.keys() if before.get(f) != filtered_after.get(f))
    outside = [f for f in paths if not matches(f, scope)]
    if outside:
        raise Failure("outside_scope", outside)
    patch = diff(folder, work_name, ignored=ignored_set)
    result = dict(
        paths=paths,
        digest=hashlib.sha256(json.dumps([before, filtered_after], sort_keys=True).encode()).hexdigest(),
        added=sum(line.startswith(b"+") and not line.startswith(b"+++ ") for line in patch.splitlines()),
        removed=sum(line.startswith(b"-") and not line.startswith(b"--- ") for line in patch.splitlines()),
    )
    if ignored:
        result["ignored_artifacts"] = ignored
    return result


def transfer(src, dest):
    if src.exists():
        atomic(dest, src.read_bytes())
        shutil.copymode(src, dest)
    else:
        dest.unlink(missing_ok=True)


def project_index(root, include):
    return {f: fingerprint(root / f) for f in files(root, project=True)
            if include is None or matches(f, include)}


def verify_base(root, base, include=None):
    if index(base) != project_index(root, include):
        raise Failure("project_changed")


def _without_ignored(change):
    if not isinstance(change, dict):
        return None
    return {k: v for k, v in change.items() if k != "ignored_artifacts"}


def matches_reviewed(folder, scope, reviewed, work_name="work", project_root=None):
    """Check snapshot equality ignoring ignored_artifacts, keeping exact legacy v0.12.0 support."""
    current = changes(folder, scope, work_name, project_root=project_root)
    if _without_ignored(current) == _without_ignored(reviewed):
        return reviewed
    if project_root is not None and isinstance(reviewed, dict) and "ignored_artifacts" not in reviewed:
        legacy = changes(folder, scope, work_name, project_root=None)
        if _without_ignored(legacy) == _without_ignored(reviewed):
            return reviewed
    return None


@contextmanager
def refresh_base(root, folder, scope, reviewed, paths, include, work_name="work"):
    base, work = (child(folder, name) for name in ("base", work_name))
    old_base, old_work = index(base), index(work)
    filter_root = root
    current = snapshot_changes(folder, scope, old_base, old_work, work_name, project_root=filter_root)
    if _without_ignored(current) != _without_ignored(reviewed):
        if ("ignored_artifacts" not in reviewed
                and _without_ignored(snapshot_changes(folder, scope, old_base, old_work, work_name))
                == _without_ignored(reviewed)):
            filter_root = None
        else:
            raise Failure("review_changed")
    # Check aliases on Windows as well as exact overlaps.
    staged = {os.path.normcase(name) for name in reviewed["paths"]}
    overlap = [name for name in paths if os.path.normcase(name) in staged]
    if overlap:
        raise Failure("base_refresh_overlap", overlap)
    project = project_index(root, include)
    actual = sorted(name for name in old_base.keys() | project.keys() if old_base.get(name) != project.get(name))
    if actual != paths:
        raise Failure("base_refresh_paths_mismatch", dict(actual=actual, requested=paths))
    updated_work = old_work.copy()
    targets = []
    for name in paths:
        if name in project:
            updated_work[name] = project[name]
        else:
            updated_work.pop(name, None)
        for snapshot in (base, work):
            target = child(snapshot, name)
            if target.is_dir():
                raise Failure("unsafe_path", name)
            targets.append((name, target, snapshot))

    with tempfile.TemporaryDirectory(prefix="refresh-base-", dir=folder) as directory:
        backup, incoming = (Path(directory) / name for name in ("before", "after"))
        copy(base, backup, include=paths)
        copy(root, incoming, project=True, include=paths)
        if (index(backup) != {name: old_base[name] for name in paths if name in old_base}
                or index(incoming) != {name: project[name] for name in paths if name in project}):
            raise Failure("base_refresh_changed")
        # Check both snapshots again before writing and keep the prior bytes until the state is saved.
        if index(base) != old_base or index(work) != old_work:
            raise Failure("review_changed")
        written = []
        created_dirs = set()
        try:
            for name, target, snapshot in targets:
                parent = target.parent
                while parent != snapshot and not parent.exists():
                    created_dirs.add(parent)
                    parent = parent.parent
                written.append((name, target))
                transfer(incoming / name, target)
            before, after = index(base), index(work)
            if before != project or after != updated_work or project_index(root, include) != project:
                raise Failure("base_refresh_changed")
            refreshed = snapshot_changes(folder, scope, before, after, work_name, project_root=filter_root)
            if _without_ignored(refreshed) != dict(_without_ignored(reviewed), digest=refreshed["digest"]):
                raise Failure("review_changed")
            yield refreshed
        except BaseException:
            for name, target in reversed(written):
                if fingerprint(target) != old_base.get(name):
                    transfer(backup / name, target)
            for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            raise


def apply(root, folder, scope, reviewed, include=None, work_name="work"):
    if matches_reviewed(folder, scope, reviewed, work_name, project_root=root) is None:
        raise Failure("review_changed")
    paths = reviewed["paths"]
    base, work = folder / "base", folder / work_name
    verify_base(root, base, include)
    for name in paths:
        if fingerprint(child(root, name)) != fingerprint(base / name):
            raise Failure("project_changed", name)
    written = []
    try:
        for name in paths:
            dest = child(root, name)
            if fingerprint(dest) != fingerprint(base / name):
                raise Failure("project_changed", name)
            written.append(name)
            transfer(work / name, dest)
    except BaseException:
        for name in reversed(written):
            dest = child(root, name)
            if fingerprint(dest) == fingerprint(work / name):
                transfer(base / name, dest)
        raise
