"""Unit tests for sync-projects parsing, config, Windows guards, and installer."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sync_projects.config import ConfigError, parse_owners, resolve_settings
from sync_projects.git_ops import (
    GitResult,
    build_git_env,
    detect_in_progress_state,
    parse_github_url,
    short_error,
    summarize_dirty,
)
from sync_projects.syncer import normalize_repo_filter


def _load_installer_module():
    spec = importlib.util.spec_from_file_location("sync_projects_install", ROOT_DIR / "install.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestGitHubUrlParser(unittest.TestCase):
    def test_valid_urls(self) -> None:
        cases = [
            ("https://github.com/alice/demo.git", "alice", "demo"),
            ("https://github.com/alice/demo", "alice", "demo"),
            ("https://github.com/alice/demo/", "alice", "demo"),
            ("https://user@github.com/Alice/My-Repo.git", "Alice", "My-Repo"),
            ("http://github.com/org/tool.git", "org", "tool"),
            ("git@github.com:alice/demo.git", "alice", "demo"),
            ("git@github.com:alice/demo", "alice", "demo"),
            ("ssh://git@github.com/alice/demo.git", "alice", "demo"),
            ("ssh://git@github.com:22/alice/demo.git", "alice", "demo"),
            ("HTTPS://GitHub.COM/Alice/CaseKeep.git", "Alice", "CaseKeep"),
        ]
        for url, owner, repo in cases:
            with self.subTest(url=url):
                parsed = parse_github_url(url)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.owner, owner)
                self.assertEqual(parsed.repo, repo)
                self.assertEqual(parsed.slug, f"{owner}/{repo}")

    def test_non_github_urls(self) -> None:
        for url in [
            None,
            "",
            "https://gitlab.com/alice/demo.git",
            "git@bitbucket.org:alice/demo.git",
            "https://evil-github.com/alice/demo.git",
            "https://github.com/alice/demo/extra",
            "/local/path/repo.git",
            "file:///tmp/repo.git",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(parse_github_url(url))


class TestDirtyAndHelpers(unittest.TestCase):
    def test_dirty_summary(self) -> None:
        self.assertFalse(summarize_dirty("").is_dirty)

        one_tracked = summarize_dirty(" M README.md")
        self.assertTrue(one_tracked.is_dirty)
        self.assertEqual(one_tracked.tracked, 1)
        self.assertEqual(one_tracked.untracked, 0)
        self.assertEqual(one_tracked.text, "1 tracked change")

        mixed = summarize_dirty(" M a.py\nA  b.py\n?? c.txt\n?? d.txt\n")
        self.assertEqual(mixed.tracked, 2)
        self.assertEqual(mixed.untracked, 2)
        self.assertEqual(mixed.text, "2 tracked changes, 2 untracked files")

    def test_short_error(self) -> None:
        self.assertEqual(short_error("\n  fatal: nope \nsecond line", ""), "fatal: nope")
        self.assertEqual(short_error("", "stdout err\n"), "stdout err")
        self.assertEqual(short_error("", ""), "unknown error")

    def test_in_progress_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp)
            self.assertIsNone(detect_in_progress_state(git_dir))
            (git_dir / "MERGE_HEAD").write_text("abc\n", encoding="utf-8")
            self.assertEqual(detect_in_progress_state(git_dir), "merge in progress")
            (git_dir / "MERGE_HEAD").unlink()
            (git_dir / "rebase-merge").mkdir()
            self.assertEqual(detect_in_progress_state(git_dir), "rebase in progress")


class TestWindowsHomeGuard(unittest.TestCase):
    def test_falls_back_to_userprofile_when_home_missing_or_lacks_gitconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            profile.mkdir()
            roaming = Path(tmp) / "roaming"
            roaming.mkdir()

            env = build_git_env(
                {"USERPROFILE": str(profile), "HOME": str(roaming)},
                platform="win32",
            )
            self.assertEqual(env["HOME"], str(profile))
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

            # Respect custom HOME when it actually has .gitconfig
            (roaming / ".gitconfig").write_text("[user]\nname = Test\n", encoding="utf-8")
            env2 = build_git_env(
                {"USERPROFILE": str(profile), "HOME": str(roaming)},
                platform="win32",
            )
            self.assertEqual(env2["HOME"], str(roaming))

    def test_non_windows_leaves_home_untouched(self) -> None:
        env = build_git_env({"HOME": "/home/tester"}, platform="linux")
        self.assertEqual(env["HOME"], "/home/tester")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")


class TestNormalizeRepoFilter(unittest.TestCase):
    def test_normalizes_paths_and_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Projects"
            repo = root / "my-app"
            sub = repo / "src"
            sub.mkdir(parents=True)

            self.assertEqual(normalize_repo_filter(".", root, cwd=repo), "my-app")
            self.assertEqual(normalize_repo_filter(".", root, cwd=sub), "my-app")
            self.assertEqual(normalize_repo_filter(".", root, cwd=root), "")
            self.assertEqual(normalize_repo_filter("./my-app/", root, cwd=root), "my-app")
            self.assertEqual(normalize_repo_filter(".\\my-app\\", root, cwd=root), "my-app")
            self.assertEqual(normalize_repo_filter(str(sub), root, cwd=Path(tmp)), "my-app")
            self.assertEqual(normalize_repo_filter("my-*", root, cwd=root), "my-*")


class TestConfigResolution(unittest.TestCase):
    def _empty_git(self, repo_dir, args) -> GitResult:
        return GitResult(1, "", "")

    def test_parse_owners_deduplicates_case_insensitively(self) -> None:
        self.assertEqual(parse_owners(["alice, Bob", "ALICE", "charlie"]), ("alice", "Bob", "charlie"))

    def test_precedence_cli_over_env_over_toml_over_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cfg_dir = home / ".config" / "sync-projects"
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / "config.toml"
            cfg_file.write_text(
                'path = "~/FromToml"\nowner = "toml-owner"\nowners = ["toml-org"]\n',
                encoding="utf-8",
            )

            def fake_git(_repo, args) -> GitResult:
                if args[-1] == "sync-projects.owner":
                    return GitResult(0, "git-owner", "")
                if args[-1] == "sync-projects.path":
                    return GitResult(0, str(home / "FromGit"), "")
                return GitResult(1, "", "")

            # TOML overrides git config
            s_toml = resolve_settings(
                env={}, platform="linux", home=home, git_runner=fake_git
            )
            self.assertEqual(s_toml.projects_path, home / "FromToml")
            self.assertEqual(s_toml.owners, ("toml-owner", "toml-org"))
            self.assertEqual(s_toml.config_file, cfg_file)

            # Env overrides TOML
            s_env = resolve_settings(
                env={
                    "SYNC_PROJECTS_PATH": str(home / "FromEnv"),
                    "SYNC_PROJECTS_OWNER": "env-a, env-b",
                },
                platform="linux",
                home=home,
                git_runner=fake_git,
            )
            self.assertEqual(s_env.projects_path, home / "FromEnv")
            self.assertEqual(s_env.owners, ("env-a", "env-b"))

            # CLI overrides Env
            s_cli = resolve_settings(
                cli_path=str(home / "FromCli"),
                cli_owners=["cli-owner"],
                env={"SYNC_PROJECTS_OWNER": "env-a"},
                platform="linux",
                home=home,
                git_runner=fake_git,
            )
            self.assertEqual(s_cli.projects_path, home / "FromCli")
            self.assertEqual(s_cli.owners, ("cli-owner",))

    def test_git_fallback_when_no_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()

            def fake_git(_repo, args) -> GitResult:
                if args[-1] == "github.user":
                    return GitResult(0, "gh-fallback", "")
                return GitResult(1, "", "")

            settings = resolve_settings(
                env={}, platform="linux", home=home, git_runner=fake_git
            )
            self.assertEqual(settings.projects_path, home / "Projects")
            self.assertEqual(settings.owners, ("gh-fallback",))

    def test_explicit_missing_config_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                resolve_settings(
                    cli_config=str(Path(tmp) / "missing.toml"),
                    env={},
                    git_runner=self._empty_git,
                )


class TestInstaller(unittest.TestCase):
    def test_posix_and_windows_launcher_install_and_remove(self) -> None:
        installer = _load_installer_module()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"

            # POSIX install
            target, _ = installer.install_launcher(
                repo_root=ROOT_DIR,
                bin_dir=bin_dir,
                platform="linux",
            )
            self.assertEqual(target.name, "sync-projects")
            self.assertTrue(target.is_file())
            self.assertIn(installer.POSIX_MARKER, target.read_text(encoding="utf-8"))

            # Re-install over managed file succeeds
            installer.install_launcher(repo_root=ROOT_DIR, bin_dir=bin_dir, platform="linux")

            # Remove managed file
            removed = installer.remove_launcher(bin_dir=bin_dir, platform="linux")
            self.assertEqual(removed, target)
            self.assertFalse(target.exists())

            # Refuse to overwrite foreign file without --force
            target.write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                installer.install_launcher(repo_root=ROOT_DIR, bin_dir=bin_dir, platform="linux")
            installer.install_launcher(
                repo_root=ROOT_DIR, bin_dir=bin_dir, platform="linux", force=True
            )
            self.assertIn(installer.POSIX_MARKER, target.read_text(encoding="utf-8"))

            # Windows .cmd generation (without touching registry)
            win_target, path_updated = installer.install_launcher(
                repo_root=ROOT_DIR,
                bin_dir=bin_dir,
                platform="win32",
                update_path=False,
                python_exe=r"C:\Python313\python.exe",
            )
            self.assertEqual(win_target.name, "sync-projects.cmd")
            self.assertFalse(path_updated)
            win_text = win_target.read_text(encoding="utf-8")
            self.assertIn(installer.WIN_MARKER, win_text)
            self.assertIn("sync-projects.py", win_text)


if __name__ == "__main__":
    unittest.main()
