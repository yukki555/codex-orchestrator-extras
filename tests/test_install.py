"""Offline integration and release hygiene tests for the companion repository."""

import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "install.sh"
LINKS = {
    "local-toolkit": {
        "plugins/local-toolkit": "plugins/local-toolkit",
        "bin/ag-peek": "plugins/local-toolkit/bin/ag-peek",
    },
    "storage-audit": {
        "plugins/storage-audit": "plugins/storage-audit",
        "bin/storage-audit": "plugins/storage-audit/bin/storage-audit",
        "bin/cpfs-audit": "plugins/storage-audit/bin/cpfs-audit",
    },
    "aliyun-pai": {"skills/aliyun-pai": "skills/aliyun-pai"},
    "conversation-organizer": {
        "skills/conversation-organizer": "skills/conversation-organizer",
    },
    "codex-ssh-manager": {"bin/codex-ssh-manager": "ops/codex-ssh-manager/codex-ssh-manager"},
    "dsw-watchdog": {"bin/dsw-watchdog": "ops/dsw-watchdog/dsw_watchdog.py"},
    "dsw-cpu-keepalive": {
        "bin/dsw-cpu-keepalive": "ops/dsw-cpu-keepalive/dsw_cpu_keepalive.py",
    },
}
LOCAL = ("local-toolkit", "conversation-organizer")
CLUSTER = (*LOCAL, "codex-ssh-manager", "storage-audit")
PAI = (*CLUSTER, "aliyun-pai", "dsw-watchdog", "dsw-cpu-keepalive")
PROFILES = {"local": LOCAL, "cluster": CLUSTER, "pai": PAI, "all": PAI}


class InstallerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.destination = self.root / "install"

    def run_installer(self, *args, destination=None, installer=INSTALLER):
        if destination is None:
            destination = self.destination
        return subprocess.run(
            [
                installer, "--plugins-dir", destination / "plugins",
                "--skills-dir", destination / "skills", "--bin-dir", destination / "bin",
                *args,
            ],
            cwd=self.root, capture_output=True, text=True, timeout=15,
        )

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_layout(self, components, destination=None):
        if destination is None:
            destination = self.destination
        expected = {link: source for component in components
                    for link, source in LINKS[component].items()}
        entries = {item.relative_to(destination).as_posix()
                   for item in destination.rglob("*")}
        self.assertEqual(entries, set(expected) | {Path(link).parts[0] for link in expected})
        for link, source in expected.items():
            with self.subTest(link=link):
                path = destination / link
                target = REPO / source
                self.assertTrue(path.is_symlink())
                self.assertEqual(os.readlink(path), str(target))
                self.assertEqual(path.resolve(strict=True), target)
                if Path(link).parts[0] == "bin":
                    self.assertTrue(path.is_file())
                    self.assertTrue(os.access(path, os.X_OK))
                else:
                    self.assertTrue(path.is_dir())

    def test_list_and_help(self):
        self.assertEqual(stat.S_IMODE(INSTALLER.stat().st_mode), 0o755)
        for option in ("--list", "--help", "-h"):
            with self.subTest(option=option):
                result = self.run_installer(option)
                self.assert_success(result)
                self.assertEqual(result.stderr, "")
                component_lines, profile_lines = result.stdout.split("Components:\n")[1].split(
                    "Profiles:\n"
                )
                self.assertCountEqual(component_lines.split(), LINKS.keys())
                found_profiles = {}
                for line in profile_lines.splitlines():
                    name, members = line.strip().split(": ", 1)
                    found_profiles[name] = tuple(members.split())
                self.assertEqual(found_profiles, PROFILES)
                if option != "--list":
                    self.assertIn("Usage:", result.stdout)
                    self.assertIn("--uninstall", result.stdout)

    def test_dry_run_makes_no_changes(self):
        result = self.run_installer("--profile", "all", "--dry-run")
        self.assert_success(result)
        self.assertEqual(result.stdout.count("[link]"), sum(map(len, LINKS.values())))
        self.assertEqual(list(self.root.iterdir()), [])

        self.assert_success(self.run_installer("--profile", "all"))
        result = self.run_installer("--profile", "all", "--uninstall", "--dry-run")
        self.assert_success(result)
        self.assertEqual(result.stdout.count("[remove]"), sum(map(len, LINKS.values())))
        self.assert_layout(PAI)

    def test_profile_local_install_and_idempotency(self):
        self.assert_success(self.run_installer("--profile", "local"))
        self.assert_layout(LOCAL)
        links = [self.destination / link for component in LOCAL for link in LINKS[component]]
        inodes = [path.lstat().st_ino for path in links]
        result = self.run_installer("--profile", "local")
        self.assert_success(result)
        self.assertEqual(result.stdout.count("[ok]"), len(links))
        self.assertEqual([path.lstat().st_ino for path in links], inodes)
        self.assert_layout(LOCAL)

    def test_profile_cluster_and_pai(self):
        for profile in ("cluster", "pai", "all"):
            with self.subTest(profile=profile):
                destination = self.root / profile
                self.assert_success(self.run_installer("--profile", profile, destination=destination))
                self.assert_layout(PROFILES[profile], destination)

        for command in ("dsw-watchdog", "dsw-cpu-keepalive"):
            with self.subTest(command=command):
                result = subprocess.run(
                    [self.root / "pai" / "bin" / command, "--help"],
                    cwd=self.root, capture_output=True, text=True, timeout=15,
                )
                self.assert_success(result)
                self.assertIn("usage:", result.stdout)

    def test_only_and_unknown_component(self):
        invalid = self.run_installer("--only", "storage-audit,missing-component")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("Unknown component: missing-component", invalid.stderr)
        self.assertFalse(self.destination.exists())

        selected = ("storage-audit", "codex-ssh-manager")
        self.assert_success(self.run_installer("--only", ",".join(selected)))
        self.assert_layout(selected)

    def test_overlapping_destinations_are_rejected(self):
        plugin = self.destination / "plugins" / "local-toolkit"
        result = self.run_installer("--only", "local-toolkit", "--bin-dir", plugin)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Selected destinations overlap", result.stderr)
        self.assertFalse(self.destination.exists())

    def test_invalid_arguments_have_no_side_effects(self):
        cases = (
            ((), "Usage:"),
            (("--profile", "missing"), "Unknown profile:"),
            (("--only",), "--only requires a value"),
            (("--only", "local-toolkit,,storage-audit"), "comma-separated"),
            (("--only", "local-toolkit storage-audit"), "Unknown component:"),
            (("--profile", "local", "--only", "local-toolkit"), "Specify one of"),
        )
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                result = self.run_installer(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.destination.exists())

    def test_conflict_protection_and_force(self):
        command = self.destination / "bin" / "ag-peek"
        command.parent.mkdir(parents=True)
        command.write_text("keep me")

        result = self.run_installer("--profile", "local")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--force", result.stderr)
        self.assertIn(str(command.resolve()), result.stderr)
        self.assertFalse(command.is_symlink())
        self.assertEqual(command.read_text(), "keep me")
        self.assertFalse((self.destination / "plugins").exists())

        result = self.run_installer("--profile", "local", "--force", "--dry-run")
        self.assert_success(result)
        self.assertIn("[replace]", result.stdout)
        self.assertEqual(command.read_text(), "keep me")
        self.assertFalse((self.destination / "plugins").exists())

        self.assert_success(self.run_installer("--profile", "local", "--force"))
        self.assert_layout(LOCAL)

    def test_force_handles_foreign_links_and_empty_directories(self):
        plugin = self.destination / "plugins" / "local-toolkit"
        plugin.mkdir(parents=True)
        command = self.destination / "bin" / "ag-peek"
        command.parent.mkdir()
        foreign = self.root / "foreign"
        command.symlink_to(foreign)
        self.assertNotEqual(self.run_installer("--profile", "local").returncode, 0)
        self.assertTrue(plugin.is_dir())
        self.assertFalse(plugin.is_symlink())
        self.assertEqual(os.readlink(command), str(foreign))

        contents = plugin / ".keep"
        contents.write_text("keep me")
        result = self.run_installer("--profile", "local", "--force")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-empty directory", result.stderr)
        self.assertEqual(contents.read_text(), "keep me")

        contents.unlink()
        self.assert_success(self.run_installer("--profile", "local", "--force"))
        self.assert_layout(LOCAL)

    def test_uninstall_only_removes_repo_symlinks(self):
        self.assert_success(self.run_installer("--profile", "cluster"))
        foreign = self.root / "foreign"
        foreign.write_text("keep me")
        foreign_link = self.destination / "bin" / "ag-peek"
        foreign_link.unlink()
        foreign_link.symlink_to(foreign)
        regular_file = self.destination / "bin" / "storage-audit"
        regular_file.unlink()
        regular_file.write_text("keep me too")
        prefix_link = self.destination / "bin" / "cpfs-audit"
        prefix_link.unlink()
        repo_prefix = REPO.with_name(REPO.name + "-other") / "missing"
        prefix_link.symlink_to(repo_prefix)
        relative_link = self.destination / "bin" / "codex-ssh-manager"
        relative_link.unlink()
        target = REPO / "install.sh"
        relative_link.symlink_to(os.path.relpath(target, relative_link.parent.resolve()))
        self.assertEqual(relative_link.resolve(strict=True), target)
        dangling_link = self.destination / "skills" / "conversation-organizer"
        dangling_link.unlink()
        dangling_link.symlink_to(REPO / "missing-dir" / "missing")

        self.assert_success(self.run_installer("--profile", "cluster", "--uninstall"))
        self.assertEqual(os.readlink(foreign_link), str(foreign))
        self.assertEqual(foreign.read_text(), "keep me")
        self.assertEqual(regular_file.read_text(), "keep me too")
        self.assertEqual(os.readlink(prefix_link), str(repo_prefix))
        expected_remaining = {foreign_link, regular_file, prefix_link}
        self.assertEqual({path for path in self.destination.rglob("*")
                          if path.is_symlink() or path.is_file()}, expected_remaining)

        self.assert_success(self.run_installer("--profile", "cluster", "--uninstall"))
        self.assert_success(self.run_installer("--profile", "cluster", "--uninstall", "--force"))
        self.assertTrue(all(not path.exists() and not path.is_symlink()
                            for path in expected_remaining))
        self.assertEqual(foreign.read_text(), "keep me")

    def test_paths_with_spaces(self):
        destination = self.root / "directory with spaces" / "custom install"
        installer = self.root / "installer alias"
        installer.symlink_to(INSTALLER)
        result = self.run_installer("--profile", "all", destination=destination, installer=installer)
        self.assert_success(result)
        self.assert_layout(PAI, destination)

    def test_default_destinations_use_home(self):
        home = self.root / "test home"
        result = subprocess.run(
            [INSTALLER, "--profile", "local"], cwd=self.root,
            env={**os.environ, "HOME": str(home)}, capture_output=True, text=True, timeout=15,
        )
        self.assert_success(result)
        for component in LOCAL:
            for link, source in LINKS[component].items():
                parent = ".local" if link.startswith("bin/") else ".gemini/config"
                self.assertEqual(os.readlink(home / parent / link), str(REPO / source))


class RepositoryHygieneTests(unittest.TestCase):
    def test_code_hygiene_no_personal_leaks(self):
        # Keep full identifiers out of the scan inputs, including this test's source.
        forbidden = (
            b"/Users/" b"mei",
            b"wu" b"jie",
            b"sheng" b"qian",
            b"10.12." b"0.168",
            b"10.12." b"0.104",
            b"10.12." b"0.143",
            b"dsw-" b"fu1j3attwpd6xz30lg",
            b"dsw-" b"qd18w327e22ivk04s6",
            b"quota" b"a5c3d64iror",
            b"quota" b"1tnhjiiuxpr",
        )
        excluded_dirs = {".git", ".venv", "venv", "__pycache__", ".pytest_cache"}
        suffixes = {".py", ".sh", ".json", ".sql"}
        matches = []
        for directory, subdirectories, filenames in os.walk(REPO):
            subdirectories[:] = sorted(set(subdirectories) - excluded_dirs)
            for filename in sorted(filenames):
                path = Path(directory) / filename
                relative = path.relative_to(REPO)
                if filename.startswith("README") and path.suffix == ".md":
                    continue
                if path.suffix not in suffixes and "bin" not in relative.parts[:-1]:
                    continue
                if path.is_symlink():
                    code = os.fsencode(os.readlink(path))
                elif path.is_file():
                    code = path.read_bytes()
                else:
                    continue
                for number, line in enumerate(code.splitlines(), 1):
                    if any(marker in line for marker in forbidden):
                        matches.append(f"{relative}:{number}")
        self.assertEqual(matches, [], "Personal identifiers found in release code.")


if __name__ == "__main__":
    unittest.main()
