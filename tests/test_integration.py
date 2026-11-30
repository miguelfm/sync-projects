"""End-to-end integration tests using real temporary Git repositories."""

from __future__ import annotations

import io
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sync_projects.cli import main as cli_main
from sync_projects.git_ops import GitHubRepo, run_git
from sync_projects.syncer import sync_workspace


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def _make_remote_parser(remotes_root: Path):
    """Parse local ``remotes/<owner>/<repo>.git`` paths as GitHub repos for real-git tests."""
    resolved_root = remotes_root.resolve()

    def parser(url: str | None) -> GitHubRepo | None:
        if not url:
            return None
        trimmed = url.strip()
        if trimmed.startswith("https://gitlab.com/"):
            return None
        candidate = Path(trimmed)
        try:
            rel = candidate.resolve().relative_to(resolved_root)
        except (OSError, ValueError):
            return None
        if len(rel.parts) != 2:
            return None
        owner = rel.parts[0]
        repo = re.sub(r"\.git$", "", rel.parts[1])
        return GitHubRepo(owner=owner, repo=repo, url=trimmed)

    return parser


class TestSyncWorkspaceIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.remotes = self.base / "remotes"
        self.projects = self.base / "Projects"
        self.staging = self.base / "staging"
        self.remotes.mkdir()
        self.projects.mkdir()
        self.staging.mkdir()
        self.url_parser = _make_remote_parser(self.remotes)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _configure_identity(self, repo: Path) -> None:
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "commit.gpgsign", "false")

    def _create_repo_pair(self, owner: str, name: str, *, local_name: str | None = None) -> tuple[Path, Path]:
        """Create a bare remote under ``remotes/<owner>/<name>.git`` and a local clone."""
        remote_dir = self.remotes / owner / f"{name}.git"
        remote_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(remote_dir)],
            check=True,
            capture_output=True,
            text=True,
        )

        # Seed initial commit via temporary staging clone
        seed = self.staging / f"seed-{owner}-{name}"
        subprocess.run(
            ["git", "clone", str(remote_dir), str(seed)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._configure_identity(seed)
        _git(seed, "checkout", "-b", "main")
        (seed / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        _git(seed, "add", "README.md")
        _git(seed, "commit", "-m", "initial commit")
        _git(seed, "push", "-u", "origin", "main")

        local_dir = self.projects / (local_name or name)
        subprocess.run(
            ["git", "clone", str(remote_dir), str(local_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._configure_identity(local_dir)
        return remote_dir, local_dir

    def _push_upstream_commit(self, remote_dir: Path, filename: str, content: str) -> None:
        pusher = self.staging / f"push-{remote_dir.stem}-{filename}"
        subprocess.run(
            ["git", "clone", str(remote_dir), str(pusher)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._configure_identity(pusher)
        (pusher / filename).write_text(content, encoding="utf-8")
        _git(pusher, "add", filename)
        _git(pusher, "commit", "-m", f"upstream {filename}")
        _git(pusher, "push", "origin", "main")

    def _commit_local(self, repo: Path, filename: str, content: str) -> None:
        (repo / filename).write_text(content, encoding="utf-8")
        _git(repo, "add", filename)
        _git(repo, "commit", "-m", f"local {filename}")

    def test_up_to_date_and_dirty_up_to_date(self) -> None:
        _, clean_repo = self._create_repo_pair("alice", "clean-app")
        _, dirty_repo = self._create_repo_pair("alice", "dirty-app")
        (dirty_repo / "notes.txt").write_text("untracked\n", encoding="utf-8")

        report = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        by_name = {r.name: r for r in report.results}
        self.assertEqual(by_name["clean-app"].status, "UP TO DATE")
        self.assertEqual(by_name["dirty-app"].status, "UP TO DATE*")
        self.assertIn("1 untracked file", by_name["dirty-app"].detail)
        self.assertEqual(report.exit_code, 0)

    def test_behind_fast_forward_pull_and_dirty_skip(self) -> None:
        rem1, local1 = self._create_repo_pair("alice", "behind-clean")
        rem2, local2 = self._create_repo_pair("alice", "behind-dirty")
        self._push_upstream_commit(rem1, "from-remote.txt", "ok\n")
        self._push_upstream_commit(rem2, "from-remote.txt", "ok\n")
        (local2 / "README.md").write_text("edited locally\n", encoding="utf-8")

        # Dry run first does not modify local1
        dry = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=("alice",),
            dry_run=True,
            url_parser=self.url_parser,
        )
        dry_by_name = {r.name: r for r in dry.results}
        self.assertEqual(dry_by_name["behind-clean"].status, "DRY RUN")
        self.assertFalse((local1 / "from-remote.txt").exists())
        self.assertEqual(dry_by_name["behind-dirty"].status, "SKIPPED")

        # Real sync fast-forwards behind-clean and skips behind-dirty
        report = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        by_name = {r.name: r for r in report.results}
        self.assertEqual(by_name["behind-clean"].status, "UPDATED")
        self.assertTrue((local1 / "from-remote.txt").exists())
        self.assertEqual(by_name["behind-dirty"].status, "SKIPPED")
        self.assertFalse((local2 / "from-remote.txt").exists())

    def test_ahead_push_ownership_cleanliness_and_branch_match(self) -> None:
        rem_owned, owned = self._create_repo_pair("alice", "owned-ahead")
        rem_third, third = self._create_repo_pair("bob", "third-party-ahead")
        rem_dirty, dirty = self._create_repo_pair("alice", "dirty-ahead")
        rem_mismatch, mismatch = self._create_repo_pair("alice", "mismatch-ahead")

        self._commit_local(owned, "a.txt", "1\n")
        self._commit_local(third, "b.txt", "2\n")
        self._commit_local(dirty, "c.txt", "3\n")
        (dirty / "untracked.tmp").write_text("x\n", encoding="utf-8")

        # Create a local branch with a different name tracking origin/main
        _git(mismatch, "checkout", "-b", "feature-local", "--track", "origin/main")
        self._commit_local(mismatch, "d.txt", "4\n")

        # Without owner configured, even owned repo push is blocked
        no_owner = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=(),
            url_parser=self.url_parser,
        )
        self.assertEqual(
            {r.name: r.status for r in no_owner.results}["owned-ahead"],
            "SKIPPED",
        )

        # With owner="alice", only owned-ahead is pushed
        report = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        by_name = {r.name: r for r in report.results}
        self.assertEqual(by_name["owned-ahead"].status, "PUSHED")
        self.assertEqual(by_name["third-party-ahead"].status, "SKIPPED")
        self.assertIn("bob", by_name["third-party-ahead"].detail)
        self.assertEqual(by_name["dirty-ahead"].status, "SKIPPED")
        self.assertIn("working tree is dirty", by_name["dirty-ahead"].detail)
        self.assertEqual(by_name["mismatch-ahead"].status, "SKIPPED")
        self.assertIn("does not match branch", by_name["mismatch-ahead"].detail)

        # Confirm commit reached bare remote for owned-ahead, not for third-party-ahead
        self.assertEqual(_git(owned, "rev-parse", "HEAD"), _git(rem_owned, "rev-parse", "main"))
        self.assertNotEqual(_git(third, "rev-parse", "HEAD"), _git(rem_third, "rev-parse", "main"))

    def test_diverged_detached_unborn_no_upstream_pruned_and_in_progress(self) -> None:
        # Diverged
        rem_div, div = self._create_repo_pair("alice", "diverged")
        self._push_upstream_commit(rem_div, "remote.txt", "r\n")
        self._commit_local(div, "local.txt", "l\n")

        # Detached HEAD
        _, detached = self._create_repo_pair("alice", "detached")
        _git(detached, "checkout", "--detach", "HEAD")

        # Unborn repo (no commits)
        unborn = self.projects / "unborn"
        unborn.mkdir()
        _git(unborn, "init", "-b", "main")

        # Branch without upstream
        _, no_up = self._create_repo_pair("alice", "no-upstream")
        _git(no_up, "checkout", "-b", "local-only")

        # Disappeared remote tracking branch
        rem_gone, gone = self._create_repo_pair("alice", "pruned-upstream")
        _git(gone, "checkout", "-b", "temp-branch")
        _git(gone, "push", "-u", "origin", "temp-branch")
        _git(rem_gone, "branch", "-D", "temp-branch")

        # Merge in progress
        _, merging = self._create_repo_pair("alice", "merging")
        (merging / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")

        # Non-GitHub remote ignored + non-Git directory ignored
        non_gh = self.projects / "gitlab-repo"
        non_gh.mkdir()
        _git(non_gh, "init", "-b", "main")
        self._configure_identity(non_gh)
        self._commit_local(non_gh, "x.txt", "x\n")
        _git(non_gh, "remote", "add", "origin", "https://gitlab.com/alice/gitlab-repo.git")
        (self.projects / "plain-folder").mkdir()

        report = sync_workspace(
            projects_root=self.projects,
            action="sync",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        by_name = {r.name: r for r in report.results}
        self.assertEqual(by_name["diverged"].status, "DIVERGED")
        self.assertEqual(by_name["detached"].status, "SKIPPED")
        self.assertEqual(by_name["detached"].branch, "detached HEAD")
        self.assertEqual(by_name["unborn"].status, "SKIPPED")
        self.assertIn("no commits yet", by_name["unborn"].detail)
        self.assertEqual(by_name["no-upstream"].status, "SKIPPED")
        self.assertIn("no upstream", by_name["no-upstream"].detail)
        self.assertEqual(by_name["pruned-upstream"].status, "SKIPPED")
        self.assertIn("no longer exists", by_name["pruned-upstream"].detail)
        self.assertEqual(by_name["merging"].status, "SKIPPED")
        self.assertIn("merge in progress", by_name["merging"].detail)
        self.assertEqual(by_name["gitlab-repo"].status, "IGNORED")
        self.assertEqual([p.name for p in report.non_git_dirs], ["plain-folder"])

    def test_worktree_deduplicates_fetch(self) -> None:
        rem, main_clone = self._create_repo_pair("alice", "wt-main")
        _git(main_clone, "branch", "feature")
        _git(main_clone, "push", "-u", "origin", "feature")
        wt_dir = self.projects / "wt-extra"
        _git(main_clone, "worktree", "add", str(wt_dir), "feature")

        fetch_calls = 0

        def counting_git(repo_dir, args):
            nonlocal fetch_calls
            if args and args[0] == "fetch":
                fetch_calls += 1
            return run_git(repo_dir, args)

        report = sync_workspace(
            projects_root=self.projects,
            action="status",
            owners=("alice",),
            git_runner=counting_git,
            url_parser=self.url_parser,
        )
        self.assertEqual(fetch_calls, 1)
        names = {r.name for r in report.results}
        self.assertIn("wt-main", names)
        self.assertIn("wt-extra [worktree]", names)

    def test_cli_smart_positional_actions_and_filters(self) -> None:
        rem, local = self._create_repo_pair("alice", "alpha-app")
        self._create_repo_pair("alice", "beta-app")
        self._push_upstream_commit(rem, "new.txt", "hello\n")

        # `sync-projects status alpha-*`
        out = io.StringIO()
        err = io.StringIO()
        code = cli_main(
            ["status", "alpha-*", "--path", str(self.projects), "--owner", "alice", "--no-color"],
            stdout=out,
            stderr=err,
            env={},
            cwd=self.projects,
            home=self.base,
            url_parser=self.url_parser,
        )
        self.assertEqual(code, 0)
        self.assertIn("alpha-app", out.getvalue())
        self.assertNotIn("beta-app", out.getvalue())
        self.assertIn("BEHIND", out.getvalue())

        # `sync-projects alpha-app` (implicit sync action!)
        out2 = io.StringIO()
        code2 = cli_main(
            ["alpha-app", "--path", str(self.projects), "--owner", "alice", "--no-color"],
            stdout=out2,
            stderr=err,
            env={},
            cwd=self.projects,
            home=self.base,
            url_parser=self.url_parser,
        )
        self.assertEqual(code2, 0)
        self.assertIn("UPDATED", out2.getvalue())
        self.assertTrue((local / "new.txt").exists())

        # Unknown action / non-matching directory -> exit code 2
        out3 = io.StringIO()
        err3 = io.StringIO()
        code3 = cli_main(
            ["not-an-action", "--path", str(self.projects), "--no-color"],
            stdout=out3,
            stderr=err3,
            env={},
            cwd=self.projects,
            home=self.base,
            url_parser=self.url_parser,
        )
        self.assertEqual(code3, 2)
        self.assertIn("not a valid action", err3.getvalue())

    def test_pull_only_push_only_dry_run_push_and_dot_filter(self) -> None:
        rem_ahead, ahead = self._create_repo_pair("alice", "ahead-repo")
        rem_behind, behind = self._create_repo_pair("alice", "behind-repo")
        self._commit_local(ahead, "local.txt", "1\n")
        self._push_upstream_commit(rem_behind, "remote.txt", "2\n")

        # pull action must pull behind-repo but leave ahead-repo unpushed
        pull_report = sync_workspace(
            projects_root=self.projects,
            action="pull",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        pull_by_name = {r.name: r for r in pull_report.results}
        self.assertEqual(pull_by_name["behind-repo"].status, "UPDATED")
        self.assertEqual(pull_by_name["ahead-repo"].status, "AHEAD")
        self.assertNotEqual(
            _git(ahead, "rev-parse", "HEAD"), _git(rem_ahead, "rev-parse", "main")
        )

        # push --dry-run must report DRY RUN without pushing
        dry_push = sync_workspace(
            projects_root=self.projects,
            action="push",
            owners=("alice",),
            dry_run=True,
            url_parser=self.url_parser,
        )
        dry_by_name = {r.name: r for r in dry_push.results}
        self.assertEqual(dry_by_name["ahead-repo"].status, "DRY RUN")
        self.assertNotEqual(
            _git(ahead, "rev-parse", "HEAD"), _git(rem_ahead, "rev-parse", "main")
        )

        # Push another remote commit to behind-repo; push-only mode must report BEHIND without pulling
        self._push_upstream_commit(rem_behind, "remote2.txt", "3\n")
        push_report = sync_workspace(
            projects_root=self.projects,
            action="push",
            owners=("alice",),
            url_parser=self.url_parser,
        )
        push_by_name = {r.name: r for r in push_report.results}
        self.assertEqual(push_by_name["ahead-repo"].status, "PUSHED")
        self.assertEqual(push_by_name["behind-repo"].status, "BEHIND")
        self.assertFalse((behind / "remote2.txt").exists())

        # `sync-projects .` from a nested subdir inside behind-repo syncs only behind-repo
        nested = behind / "sub" / "dir"
        nested.mkdir(parents=True)
        out = io.StringIO()
        err = io.StringIO()
        code = cli_main(
            [".", "--path", str(self.projects), "--owner", "alice", "--no-color"],
            stdout=out,
            stderr=err,
            env={},
            cwd=nested,
            home=self.base,
            url_parser=self.url_parser,
        )
        self.assertEqual(code, 0)
        self.assertIn("behind-repo", out.getvalue())
        self.assertNotIn("ahead-repo", out.getvalue())
        self.assertTrue((behind / "remote2.txt").exists())


if __name__ == "__main__":
    unittest.main()
