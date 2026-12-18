"""Reproducible, offline four-way C benchmark. Never invokes a model."""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile

TASK = """Исправь только interval.c. Функция elapsed возвращает 1, если с начала
прошло не меньше period тиков, иначе 0. Таймер uint32_t может перейти через ноль
один раз. Нулевой period истекает сразу. Не используй 64-битные операции.
Собери gcc -std=c11 -Wall -Wextra -Werror interval.c test.c -o check и запусти check.
"""
START = """#include <stdint.h>
int elapsed(uint32_t now, uint32_t start, uint32_t period) {
    return now >= start + period;
}
"""
TEST = """#include <stdint.h>
#include <assert.h>
int elapsed(uint32_t, uint32_t, uint32_t);
int main(void) {
    assert(elapsed(7, 5, 2) == 1);
    assert(elapsed(6, 5, 2) == 0);
    assert(elapsed(0, 0, 0) == 1);
    assert(elapsed(UINT32_MAX, UINT32_MAX-1, 3) == 0);
    assert(elapsed(0, UINT32_MAX-1, 3) == 0);
    assert(elapsed(1, UINT32_MAX-1, 3) == 1);
    assert(elapsed(0, 1, UINT32_MAX) == 1);
    return 0;
}
"""
REV = hashlib.sha256((TASK + START + TEST).encode()).hexdigest()


def prepare(root):
    root.mkdir(parents=True)
    for mode in "ABCD":
        project = root / mode
        project.mkdir()
        for name, text in [("TASK.md", TASK), ("interval.c", START), ("test.c", TEST)]:
            (project / name).write_bytes(text.encode())


def verify(project):
    if (project / "test.c").read_bytes() != TEST.encode() or (project / "TASK.md").read_bytes() != TASK.encode():
        raise ValueError("Benchmark inputs were modified")
    # Some Windows GCC builds cannot use a Unicode TEMP directory.
    base = Path.cwd() if os.name == "nt" and str(Path.cwd()).isascii() else None
    with tempfile.TemporaryDirectory(dir=base) as temp:
        for name in ("interval.c", "test.c"):
            (Path(temp) / name).write_bytes((project / name).read_bytes())
        env = dict(os.environ, TMPDIR=".", TMP=".", TEMP=".")
        env.pop("OPENROUTER_API_KEY", None)
        compiler = shutil.which("gcc") or "gcc"
        if os.name == "nt":
            import ctypes
            short = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.kernel32.GetShortPathNameW(compiler, short, len(short)):
                compiler = short.value
        flags = ["-no-canonical-prefixes"] if os.name == "nt" else []
        build = subprocess.run([compiler, *flags, "-std=c11", "-Wall", "-Wextra", "-Werror",
                                "interval.c", "test.c", "-o", "check.exe"], cwd=temp, env=env, timeout=30)
        passed = None if build.returncode else subprocess.run(
            [str(Path(temp).resolve() / "check.exe")], cwd=temp, env=env, timeout=5).returncode == 0
    return dict(mode=project.name, revision=REV, build="failed" if build.returncode else "passed",
                tests="skipped" if passed is None else "passed" if passed else "failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "verify"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.directory)
        print(REV)
    else:
        result = verify(args.directory)
        print(json.dumps(result))
        raise SystemExit(result["tests"] != "passed")
