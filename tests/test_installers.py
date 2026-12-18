"""Run lifecycle checks in temporary directories using a real shell."""
import argparse
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from zipfile import ZipFile

import yaml

from build_install_prompt import checked_payload

PACKAGE = Path(__file__).resolve().parents[1]
SKILL = Path(".agents/skills/orchestrator")
PAYLOAD = [SKILL / name for name in ("SKILL.md", "agents/openai.yaml", "references/models.md")]
PAYLOAD += [SKILL / "scripts" / name for name in ("orchestrator.py", "provider.py", "workspace.py")]
STATE = Path(".codex-orchestrator")
MANIFEST = STATE / "manifest"
BEGIN = b"<!-- codex-orchestrator:begin -->"
END = b"<!-- codex-orchestrator:end -->\n"
SHELL = ""
OTHER_SHELL = ""


def snapshot(root):
    return {
        item.relative_to(root).as_posix(): item.read_bytes() if item.is_file() else None
        for item in root.rglob("*")
    }


class InstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="orchestrator tests ")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.project = self.temp / "Рабочий проект"
        self.project.mkdir()
        self.home = self.temp / "codex home"
        self.home.mkdir()
        (self.home / "config.toml").write_text('model = "test-fixture"\n', encoding="utf-8")
        self.before_home = snapshot(self.home)

    def tearDown(self):
        self.assertEqual(self.before_home, snapshot(self.home))

    def command(self, operation="install", *, dry=False, package=PACKAGE,
                current=False, fails=False, shell=None):
        executable = shell or SHELL
        if Path(executable).stem.lower() == "bash":
            command = [executable, (package / f"scripts/{operation}.sh").as_posix()]
            project_option, dry_option = "--project", "--dry-run"
        else:
            command = [executable, "-NoProfile", "-NonInteractive"]
            if os.name == "nt":
                command += ["-ExecutionPolicy", "Bypass"]
            command += ["-File", str(package / f"scripts/{operation}.ps1")]
            project_option, dry_option = "-Project", "-DryRun"
        if not current:
            command += [project_option, self.project.as_posix()]
        if dry:
            command += [dry_option]
        result = subprocess.run(
            command, cwd=self.project, env={**os.environ, "CODEX_HOME": str(self.home)},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
        )
        output = result.stdout.decode("utf-8", errors="replace")
        if fails:
            self.assertNotEqual(result.returncode, 0, output)
        else:
            self.assertEqual(result.returncode, 0, output)
        return output

    def write(self, relative, content):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def assert_installed(self, package=PACKAGE):
        for relative in PAYLOAD:
            self.assertEqual((self.project / relative).read_bytes(), (package / relative).read_bytes())
        self.assertEqual((self.project / "AGENTS.md").read_bytes().count(BEGIN), 1)
        self.assertIn(b"version " + (package / "VERSION").read_bytes().strip(),
                      (self.project / MANIFEST).read_bytes())

    def test_empty_project_preview_idempotency_and_removal(self):
        self.command(dry=True, current=True)
        self.assertEqual(snapshot(self.project), {})
        self.command(current=True)
        self.assert_installed()
        installed = snapshot(self.project)
        self.assertIn("Already up to date", self.command())
        self.command("uninstall", dry=True)
        self.assertEqual(installed, snapshot(self.project))
        self.command("uninstall")
        self.assertFalse((self.project / "AGENTS.md").exists())
        self.assertFalse((self.project / SKILL).exists())
        self.assertFalse((self.project / MANIFEST).exists())
        removed = snapshot(self.project)
        self.command("uninstall")
        self.assertEqual(removed, snapshot(self.project))

    def test_git_project_and_user_files(self):
        self.assertFalse((self.project / ".git").exists())
        subprocess.run(["git", "-C", str(self.project), "init", "-q"], check=True)
        initial_git = snapshot(self.project / ".git")
        instructions = b"\xef\xbb\xbf# Existing\r\n\r\n" + "Пользовательские правила".encode()
        agents = self.write("AGENTS.md", instructions)
        config = self.write(".codex/config.toml", b'[agents]\nmax_threads = 2\n')
        role = self.write(".codex/agents/local.toml", b'name = "local"\n')
        other = self.write(".agents/skills/another/SKILL.md", b"unrelated skill\n")
        protected = {path: path.read_bytes() for path in (config, role, other)}
        self.command()
        self.assert_installed()
        self.assertEqual(agents.read_bytes().split(END)[1], instructions[3:])
        updated = instructions + b"\r\n# Later edit\r\n"
        agents.write_bytes(agents.read_bytes() + b"\r\n# Later edit\r\n")
        added = self.write(SKILL / "references/mine.md", b"user resource")
        self.command("uninstall")
        self.assertEqual(agents.read_bytes(), updated)
        self.assertEqual(added.read_bytes(), b"user resource")
        self.assertEqual(initial_git, snapshot(self.project / ".git"))
        self.assertEqual(protected, {path: path.read_bytes() for path in protected})
        self.assertEqual(tomllib.loads(config.read_text())["agents"]["max_threads"], 2)

    def test_updates_and_backups(self):
        instructions = self.write("AGENTS.md", b"# User file")
        self.command()
        previous = {relative: (self.project / relative).read_bytes()
                    for relative in [PAYLOAD[0], MANIFEST, Path("AGENTS.md")]}
        version_next = self.temp / "next version"
        for name in ("scripts", ".agents"):
            shutil.copytree(PACKAGE / name, version_next / name)
        (version_next / "VERSION").write_bytes(b"0.2.1\n")
        skill_file = version_next / PAYLOAD[0]
        skill_file.write_bytes(skill_file.read_bytes() + b"\nNew release.\n")
        block = version_next / "scripts/agents-block.md"
        block.write_bytes(block.read_bytes() + b"\nUpdated invocation instruction.\n")
        before = snapshot(self.project)
        self.command(package=version_next, dry=True)
        self.assertEqual(before, snapshot(self.project))
        self.command(package=version_next)
        self.assert_installed(version_next)
        backups = list((self.project / STATE / "backups").iterdir())
        for relative, content in previous.items():
            self.assertTrue(any((folder / relative).is_file()
                                and (folder / relative).read_bytes() == content for folder in backups))
        self.command("uninstall", package=version_next)
        self.assertEqual(instructions.read_bytes(), b"# User file")

    def test_upgrade_v1_and_keep_history(self):
        self.command()
        manifest = self.project / MANIFEST
        lines = manifest.read_bytes().splitlines()[:7]
        lines[:2] = [b"codex-orchestrator/1", b"version 0.1.0"]
        manifest.write_bytes(b"\n".join(lines) + b"\n")
        for path in PAYLOAD[3:]:
            (self.project / path).unlink()
        journal = self.write(STATE / "stats/usage.jsonl", b"existing history")
        conflict = self.write(PAYLOAD[-1], b"unmanaged")
        self.command(fails=True)
        self.assertEqual(conflict.read_bytes(), b"unmanaged")
        conflict.unlink()
        self.command()
        self.assert_installed()
        self.assertTrue(manifest.read_bytes().startswith(b"codex-orchestrator/2\n"))
        self.command("uninstall")
        self.assertEqual(journal.read_bytes(), b"existing history")

    def test_missing_package_file_and_operation_lock(self):
        partial = self.temp / "partial distribution"
        for name in ("scripts", ".agents"):
            shutil.copytree(PACKAGE / name, partial / name)
        shutil.copyfile(PACKAGE / "VERSION", partial / "VERSION")
        (partial / PAYLOAD[-1]).unlink()
        self.command(package=partial, fails=True)
        self.assertEqual(snapshot(self.project), {})

        lock = self.project / ".codex-orchestrator.lock"
        lock.mkdir()
        before = snapshot(self.project)
        self.command(fails=True)
        self.assertEqual(before, snapshot(self.project))

    def test_unmanaged_skill_conflict(self):
        self.write(PAYLOAD[0], b"I already belong to this project.")
        before = snapshot(self.project)
        self.assertIn("unmanaged skill", self.command(fails=True).lower())
        self.assertEqual(before, snapshot(self.project))

    def test_edited_skill_and_managed_block_are_preserved(self):
        self.command()
        payload = self.write(PAYLOAD[0], b"Modified skill.")
        before = snapshot(self.project)
        self.assertIn("was edited", self.command("uninstall", fails=True))
        self.command(fails=True)
        self.assertEqual(before, snapshot(self.project))
        payload.write_bytes((PACKAGE / PAYLOAD[0]).read_bytes())
        agents = self.project / "AGENTS.md"
        agents.write_bytes(agents.read_bytes().replace(END, b"edited\n" + END))
        before = snapshot(self.project)
        self.command("uninstall", fails=True)
        self.assertEqual(before, snapshot(self.project))

    def test_malformed_markers(self):
        for content in [BEGIN + b"\n", BEGIN + b"\r\n" + END, b"inline " + END]:
            with self.subTest(content=content):
                self.write("AGENTS.md", content)
                before = snapshot(self.project)
                self.command(fails=True)
                self.assertEqual(before, snapshot(self.project))

    def test_rejects_directory_link(self):
        outside = self.temp / "unrelated"
        outside.mkdir()
        (outside / "sentinel").write_bytes(b"keep")
        try:
            (self.project / ".agents").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            if os.name != "nt":
                self.skipTest(f"Directory symlinks are unavailable: {error}")
            junction = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(self.project / ".agents"), str(outside)],
                capture_output=True,
            )
            if junction.returncode != 0:
                self.skipTest(f"Directory links are unavailable: {error}")
        self.command(dry=True, fails=True)
        self.command(fails=True)
        self.assertEqual(snapshot(outside), {"sentinel": b"keep"})

    def test_cross_shell_manifest(self):
        if not OTHER_SHELL:
            self.skipTest("No second shell supplied")
        self.command()
        self.assertIn("Already up to date", self.command(shell=OTHER_SHELL))
        self.command("uninstall", shell=OTHER_SHELL)
        self.assertFalse((self.project / MANIFEST).exists())

    def test_standalone_prompt_installation(self):
        distribution = self.temp / "prompt package"
        with ZipFile(BytesIO(checked_payload())) as archive:
            archive.extractall(distribution)
        self.command(package=distribution, dry=True)
        self.assertEqual(snapshot(self.project), {})
        self.command(package=distribution)
        self.assert_installed(distribution)
        self.command("uninstall", package=distribution)
        self.assertFalse((self.project / MANIFEST).exists())

    def test_formats_and_package(self):
        self.command()
        skill = (self.project / PAYLOAD[0]).read_text(encoding="utf-8")
        _, frontmatter, _ = skill.split("---\n", 2)
        metadata = yaml.safe_load(frontmatter)
        self.assertEqual(metadata["name"], "orchestrator")
        self.assertTrue(metadata["description"])
        config = yaml.safe_load((self.project / PAYLOAD[1]).read_text(encoding="utf-8"))
        self.assertIs(config["policy"]["allow_implicit_invocation"], False)
        self.assertTrue(config["interface"]["display_name"])
        self.assertTrue((self.project / PAYLOAD[2]).is_file())
        self.assertIn(str(PAYLOAD[0].as_posix()), (self.project / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertTrue(tomllib.loads((self.home / "config.toml").read_text())["model"])
        workflow = yaml.safe_load((PACKAGE / ".github/workflows/test.yml").read_text())
        self.assertEqual(set(workflow["on"]), {"push", "pull_request"})
        self.assertIn("lifecycle", workflow["jobs"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", required=True, help="bash, pwsh or powershell executable")
    parser.add_argument("--other-shell", help="optional second shell for manifest interoperability")
    args = parser.parse_args()
    SHELL, OTHER_SHELL = args.shell, args.other_shell or ""
    unittest.main(argv=[__file__, "-v"])
