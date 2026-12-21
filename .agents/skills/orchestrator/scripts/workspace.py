"""Snapshots of regular project files, review and guarded application."""
from contextlib import contextmanager
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from provider import Failure, KEY

STATE = ".codex-orchestrator"
CACHES = {".pytest_cache", ".ruff_cache", ".mypy_cache"}
SKIP = CACHES | {STATE, STATE + ".lock", ".git", ".agents", ".codex", ".ssh", ".aws",
        ".venv", "node_modules", ".pio", "__pycache__", "build", "dist", "target",
        "agents.md", "agents.override.md", ".npmrc", ".netrc", ".pypirc", ".gnupg"}
PRIVATE = (".env*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
           "credentials*", "secrets*", "*.jks", ".git*config", "auth.json")


def child(root, name):
    path = root
    for part in name.split("/"):
        if (part in ("", ".", "..") or "\\" in part or ":" in part
                or part.rstrip(" .") != part or Path(part).is_reserved()):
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


@contextmanager
def lock(root):
    path = child(root, STATE + ".lock")
    try:
        path.mkdir()
    except FileExistsError:
        raise Failure("project_busy") from None
    try:
        yield
    finally:
        path.rmdir()


def eligible(name):
    for part in name.lower().split("/"):
        if part in SKIP or any(fnmatch.fnmatchcase(part, pat) for pat in PRIVATE):
            return False
    return True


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


def copy(source, target, project=False, include=None):
    if not source.is_dir() or source.resolve() != source.absolute() or target.exists() and any(target.iterdir()):
        raise Failure("unsafe_snapshot")
    target.mkdir(parents=True, exist_ok=True)
    secret = os.environ.get(KEY, "").encode()
    for name in files(source, project):
        if include is not None and not matches(name, include):
            continue
        src, dst = source / name, child(target, name)
        if secret and secret in src.read_bytes():
            raise Failure("secret_in_workspace")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def diff(folder, work_name="work"):
    # Older snapshots and independent checks may contain ignored caches.
    for side in ("base", work_name):
        for _, dirs, names in os.walk(folder / side):
            if any(name.lower() in CACHES for name in dirs + names):
                with tempfile.TemporaryDirectory() as tmp:
                    clean = Path(tmp).resolve()
                    for part in ("base", work_name):
                        copy(folder / part, clean / part)
                    return git_diff(clean, work_name)
    return git_diff(folder, work_name)


def git_diff(folder, work_name):
    result = subprocess.run(["git", "diff", "--no-index", "--no-ext-diff", "--no-textconv",
                             "--no-color", "--", "base", work_name], cwd=folder,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_env())
    if result.returncode not in (0, 1):
        raise Failure("diff_failed")
    return result.stdout


def changes(folder, scope, work_name="work"):
    base, work = (child(folder, name) for name in ("base", work_name))
    if not base.is_dir() or not work.is_dir():
        raise Failure("no_snapshot")
    return snapshot_changes(folder, scope, index(base), index(work), work_name)


def snapshot_changes(folder, scope, before, after, work_name="work"):
    paths = sorted(f for f in before.keys() | after.keys() if before.get(f) != after.get(f))
    outside = [f for f in paths if not matches(f, scope)]
    if outside:
        raise Failure("outside_scope", outside)
    patch = diff(folder, work_name)
    return dict(paths=paths, digest=hashlib.sha256(json.dumps([before, after], sort_keys=True).encode()).hexdigest(),
                added=sum(line.startswith(b"+") and not line.startswith(b"+++ ") for line in patch.splitlines()),
                removed=sum(line.startswith(b"-") and not line.startswith(b"--- ") for line in patch.splitlines()))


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


@contextmanager
def refresh_base(root, folder, scope, reviewed, paths, include, work_name="work"):
    base, work = (child(folder, name) for name in ("base", work_name))
    old_base, old_work = index(base), index(work)
    if snapshot_changes(folder, scope, old_base, old_work, work_name) != reviewed:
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
            refreshed = snapshot_changes(folder, scope, before, after, work_name)
            if refreshed != dict(reviewed, digest=refreshed["digest"]):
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
    if changes(folder, scope, work_name) != reviewed:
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
