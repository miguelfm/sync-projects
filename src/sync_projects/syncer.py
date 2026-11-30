"""Core workspace synchronization engine with strict Git safety invariants."""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import os
from pathlib import Path
import re
from typing import Callable, Sequence

from .git_ops import (
    GitHubRepo,
    GitResult,
    detect_in_progress_state,
    parse_github_url,
    resolve_git_path,
    run_git,
    short_error,
    summarize_dirty,
)

VALID_ACTIONS: tuple[str, ...] = ("sync", "status", "pull", "push")
_GLOB_CHARS_RE = re.compile(r"[\*\?\[\]]")


@dataclass(frozen=True)
class RepoResult:
    """Outcome for a single inspected repository directory."""

    name: str
    branch: str
    status: str
    detail: str
    category: str  # uptodate | updated | pushed | attention | skipped | error
    color: str  # green | cyan | yellow | red | dim


@dataclass
class SyncReport:
    """Aggregated result of a workspace synchronization run."""

    action: str
    projects_root: Path
    owners: tuple[str, ...]
    dry_run: bool
    no_fetch: bool
    results: list[RepoResult] = field(default_factory=list)
    non_git_dirs: list[Path] = field(default_factory=list)
    unmatched_patterns: list[str] = field(default_factory=list)
    filters: list[str] = field(default_factory=list)

    def count(self, category: str) -> int:
        return sum(1 for item in self.results if item.category == category)

    @property
    def exit_code(self) -> int:
        if self.count("error") > 0:
            return 1
        if self.filters and not self.results:
            return 1
        return 0


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def normalize_repo_filter(
    value: str,
    root: Path,
    *,
    cwd: Path | None = None,
) -> str:
    """Normalize a repository filter token (folder name, glob, or local path)."""
    cleaned = value.strip()
    if not cleaned:
        return ""

    if not _GLOB_CHARS_RE.search(cleaned):
        base = Path.cwd() if cwd is None else cwd
        candidate = Path(cleaned).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        try:
            if candidate.is_dir():
                resolved = candidate.resolve()
                resolved_root = root.resolve()
                if resolved == resolved_root:
                    return ""
                if resolved.is_relative_to(resolved_root):
                    rel_parts = resolved.relative_to(resolved_root).parts
                    if rel_parts:
                        return rel_parts[0]
        except OSError:
            pass

    cleaned = re.sub(r"^\.[\\/]+", "", cleaned)
    cleaned = cleaned.rstrip("\\/")
    return cleaned


def match_dir_name(name: str, pattern: str) -> bool:
    """Match a directory name against a glob pattern using OS filename rules."""
    return fnmatch.fnmatch(name, pattern)


def list_subdirectories(root: Path) -> list[Path]:
    """Return immediate child directories of ``root`` sorted by name."""
    dirs = [entry for entry in root.iterdir() if entry.is_dir()]
    dirs.sort(key=lambda p: p.name.casefold())
    return dirs


def sync_workspace(
    *,
    projects_root: Path,
    action: str = "sync",
    filters: Sequence[str] = (),
    owners: Sequence[str] = (),
    dry_run: bool = False,
    no_fetch: bool = False,
    on_result: Callable[[RepoResult], None] | None = None,
    git_runner: Callable[[Path | None, Sequence[str]], GitResult] = run_git,
    url_parser: Callable[[str | None], GitHubRepo | None] = parse_github_url,
) -> SyncReport:
    """Inspect and safely synchronize GitHub repositories inside ``projects_root``."""
    resolved_root = projects_root.resolve()
    normalized_owners = tuple(owners)
    allowed_owners_lower = {o.lower() for o in normalized_owners}
    normalized_filters = [f for f in filters if f]

    report = SyncReport(
        action=action,
        projects_root=resolved_root,
        owners=normalized_owners,
        dry_run=dry_run,
        no_fetch=no_fetch,
        filters=normalized_filters,
    )

    all_dirs_in_root = list_subdirectories(resolved_root)

    if normalized_filters:
        for pattern in normalized_filters:
            if not any(match_dir_name(d.name, pattern) for d in all_dirs_in_root):
                report.unmatched_patterns.append(pattern)

        selected_dirs = [
            d
            for d in all_dirs_in_root
            if any(match_dir_name(d.name, pattern) for pattern in normalized_filters)
        ]
    else:
        selected_dirs = all_dirs_in_root

    git_dirs: list[Path] = []
    for d in selected_dirs:
        if (d / ".git").exists():
            git_dirs.append(d)
        else:
            report.non_git_dirs.append(d)

    if not git_dirs:
        return report

    fetch_cache: dict[tuple[str, str], GitResult] = {}

    def record(
        name: str,
        branch: str,
        status: str,
        detail: str,
        category: str,
        color: str,
    ) -> None:
        item = RepoResult(
            name=name,
            branch=branch,
            status=status,
            detail=detail,
            category=category,
            color=color,
        )
        report.results.append(item)
        if on_result is not None:
            on_result(item)

    for repo_dir in git_dirs:
        dot_git = repo_dir / ".git"
        is_worktree = dot_git.is_file()
        display_name = f"{repo_dir.name} [worktree]" if is_worktree else repo_dir.name

        # 1. Verify valid Git directory and resolve git-dir / git-common-dir
        git_dir_res = git_runner(repo_dir, ["rev-parse", "--git-dir"])
        if git_dir_res.returncode != 0:
            record(
                display_name,
                "",
                "ERROR",
                f"invalid Git repository: {short_error(git_dir_res.stderr, git_dir_res.stdout)}",
                "error",
                "red",
            )
            continue
        resolved_git_dir = resolve_git_path(repo_dir, git_dir_res.stdout)

        common_dir_res = git_runner(repo_dir, ["rev-parse", "--git-common-dir"])
        resolved_common_dir = (
            resolve_git_path(repo_dir, common_dir_res.stdout)
            if common_dir_res.returncode == 0 and common_dir_res.stdout
            else resolved_git_dir
        )

        # 2. Detect incomplete Git operations (merge, rebase, cherry-pick, revert, bisect)
        in_progress = detect_in_progress_state(resolved_git_dir)
        if in_progress:
            record(
                display_name,
                "",
                "SKIPPED",
                f"{in_progress}; finish it manually before syncing",
                "attention",
                "yellow",
            )
            continue

        # 3. Verify HEAD and active branch
        head_check = git_runner(repo_dir, ["rev-parse", "--verify", "HEAD"])
        branch_res = git_runner(repo_dir, ["symbolic-ref", "--quiet", "--short", "HEAD"])

        if head_check.returncode != 0:
            branch_label = branch_res.stdout if branch_res.returncode == 0 and branch_res.stdout else "unborn"
            record(
                display_name,
                branch_label,
                "SKIPPED",
                "repository has no commits yet",
                "attention",
                "yellow",
            )
            continue

        if branch_res.returncode != 0 or not branch_res.stdout:
            record(
                display_name,
                "detached HEAD",
                "SKIPPED",
                "detached HEAD; check out a branch to sync",
                "attention",
                "yellow",
            )
            continue
        branch = branch_res.stdout

        # 4. Identify remote (branch remote if configured, else origin) and verify GitHub URL
        remote_cfg = git_runner(repo_dir, ["config", "--get", f"branch.{branch}.remote"])
        remote_name = (
            remote_cfg.stdout.strip()
            if remote_cfg.returncode == 0 and remote_cfg.stdout.strip()
            else "origin"
        )

        fetch_url_res = git_runner(repo_dir, ["remote", "get-url", remote_name])
        if fetch_url_res.returncode != 0 or not fetch_url_res.stdout:
            record(
                display_name,
                branch,
                "SKIPPED",
                f"no remote '{remote_name}' configured",
                "attention",
                "yellow",
            )
            continue

        gh_fetch = url_parser(fetch_url_res.stdout)
        if gh_fetch is None:
            record(
                display_name,
                branch,
                "IGNORED",
                f"remote '{remote_name}' is not on GitHub ({fetch_url_res.stdout})",
                "skipped",
                "dim",
            )
            continue

        push_url_res = git_runner(repo_dir, ["remote", "get-url", "--push", remote_name])
        gh_push = (
            url_parser(push_url_res.stdout)
            if push_url_res.returncode == 0 and push_url_res.stdout
            else gh_fetch
        )
        is_owned_repo = (
            gh_push is not None and gh_push.owner.lower() in allowed_owners_lower
        )
        repo_slug = gh_fetch.slug

        # 5. Fetch (deduplicated per common git dir + remote for worktrees)
        if not no_fetch:
            cache_key = (os.path.normcase(str(resolved_common_dir)), remote_name)
            if cache_key not in fetch_cache:
                fetch_cache[cache_key] = git_runner(
                    repo_dir, ["fetch", "--prune", remote_name]
                )
            cached_fetch = fetch_cache[cache_key]
            if cached_fetch.returncode != 0:
                record(
                    display_name,
                    branch,
                    "ERROR",
                    f"git fetch failed ({repo_slug}): {short_error(cached_fetch.stderr, cached_fetch.stdout)}",
                    "error",
                    "red",
                )
                continue

        # 6. Inspect working tree state
        status_res = git_runner(repo_dir, ["status", "--porcelain=v1"])
        if status_res.returncode != 0:
            record(
                display_name,
                branch,
                "ERROR",
                f"git status failed: {short_error(status_res.stderr, status_res.stdout)}",
                "error",
                "red",
            )
            continue
        dirty = summarize_dirty(status_res.stdout)

        # 7. Verify upstream tracking branch
        upstream_ref_res = git_runner(
            repo_dir, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
        )
        upstream_verify = git_runner(repo_dir, ["rev-parse", "--verify", "@{u}"])
        if upstream_ref_res.returncode != 0 or upstream_verify.returncode != 0:
            merge_cfg = git_runner(
                repo_dir, ["config", "--get", f"branch.{branch}.merge"]
            )
            if merge_cfg.returncode == 0 and merge_cfg.stdout:
                record(
                    display_name,
                    branch,
                    "SKIPPED",
                    f"tracked remote branch no longer exists on {repo_slug} (check manually)",
                    "attention",
                    "yellow",
                )
            else:
                dirty_note = f"; {dirty.text}" if dirty.is_dirty else ""
                record(
                    display_name,
                    branch,
                    "SKIPPED",
                    f"local branch has no upstream on GitHub{dirty_note}",
                    "attention",
                    "yellow",
                )
            continue
        upstream = upstream_ref_res.stdout

        # 8. Compute ahead/behind counts relative to upstream
        counts_res = git_runner(
            repo_dir, ["rev-list", "--left-right", "--count", "HEAD...@{u}"]
        )
        if counts_res.returncode != 0:
            record(
                display_name,
                branch,
                "ERROR",
                f"could not compare with {upstream}",
                "error",
                "red",
            )
            continue

        parts = counts_res.stdout.strip().split()
        if len(parts) != 2:
            record(
                display_name,
                branch,
                "ERROR",
                f"unexpected rev-list output for {upstream}: {counts_res.stdout!r}",
                "error",
                "red",
            )
            continue
        ahead, behind = int(parts[0]), int(parts[1])

        # 9. Decide safe action
        if ahead == 0 and behind == 0:
            if dirty.is_dirty:
                record(
                    display_name,
                    branch,
                    "UP TO DATE*",
                    f"in sync with {upstream}, but has local changes ({dirty.text})",
                    "attention",
                    "yellow",
                )
            else:
                owner_tag = (
                    f" [read-only: {gh_fetch.owner}]"
                    if allowed_owners_lower and not is_owned_repo
                    else ""
                )
                record(
                    display_name,
                    branch,
                    "UP TO DATE",
                    f"{upstream}{owner_tag}",
                    "uptodate",
                    "green",
                )
            continue

        if ahead > 0 and behind > 0:
            dirty_note = f"; {dirty.text}" if dirty.is_dirty else ""
            record(
                display_name,
                branch,
                "DIVERGED",
                f"+{ahead} local / -{behind} on {upstream}{dirty_note} (manual integration required)",
                "attention",
                "yellow",
            )
            continue

        # Strictly behind (behind > 0, ahead == 0) -> candidate for fast-forward pull
        if behind > 0:
            if action in ("status", "push"):
                dirty_note = f"; {dirty.text}" if dirty.is_dirty else ""
                record(
                    display_name,
                    branch,
                    "BEHIND",
                    f"-{_plural(behind, 'commit')} behind {upstream}{dirty_note}",
                    "attention",
                    "yellow",
                )
                continue

            if dirty.is_dirty:
                record(
                    display_name,
                    branch,
                    "SKIPPED",
                    f"-{_plural(behind, 'commit')} behind {upstream}, but working tree is dirty ({dirty.text})",
                    "attention",
                    "yellow",
                )
                continue

            if dry_run:
                record(
                    display_name,
                    branch,
                    "DRY RUN",
                    f"would fast-forward {_plural(behind, 'commit')} from {upstream}",
                    "updated",
                    "cyan",
                )
                continue

            ff_res = git_runner(repo_dir, ["merge", "--ff-only", "@{u}"])
            if ff_res.returncode != 0:
                record(
                    display_name,
                    branch,
                    "ERROR",
                    f"merge --ff-only failed from {upstream}: {short_error(ff_res.stderr, ff_res.stdout)}",
                    "error",
                    "red",
                )
                continue

            record(
                display_name,
                branch,
                "UPDATED",
                f"fast-forwarded {_plural(behind, 'commit')} from {upstream}",
                "updated",
                "cyan",
            )
            continue

        # Strictly ahead (ahead > 0, behind == 0) -> candidate for safe push
        if ahead > 0:
            if action in ("status", "pull"):
                dirty_note = f"; {dirty.text}" if dirty.is_dirty else ""
                ext_note = (
                    f" [third-party: {gh_fetch.owner}]"
                    if allowed_owners_lower and not is_owned_repo
                    else ""
                )
                record(
                    display_name,
                    branch,
                    "AHEAD",
                    f"+{_plural(ahead, 'commit')} ahead of {upstream}{dirty_note}{ext_note}",
                    "attention",
                    "yellow",
                )
                continue

            if not is_owned_repo:
                if not allowed_owners_lower:
                    detail = (
                        f"+{_plural(ahead, 'commit')} ahead of {upstream}, "
                        "but no allowed push owner is configured "
                        "(use --owner, SYNC_PROJECTS_OWNER, or config.toml)"
                    )
                else:
                    remote_owner = gh_push.owner if gh_push is not None else "non-GitHub"
                    detail = (
                        f"+{_plural(ahead, 'commit')} ahead of {upstream}, "
                        f"but push remote belongs to '{remote_owner}' (push blocked for safety)"
                    )
                record(display_name, branch, "SKIPPED", detail, "attention", "yellow")
                continue

            if dirty.is_dirty:
                record(
                    display_name,
                    branch,
                    "SKIPPED",
                    f"+{_plural(ahead, 'commit')} to push to {upstream}, but working tree is dirty ({dirty.text})",
                    "attention",
                    "yellow",
                )
                continue

            expected_upstream = f"{remote_name}/{branch}"
            if upstream != expected_upstream:
                record(
                    display_name,
                    branch,
                    "SKIPPED",
                    f"+{_plural(ahead, 'commit')} ahead, but upstream '{upstream}' does not match branch '{branch}' (push manually)",
                    "attention",
                    "yellow",
                )
                continue

            if dry_run:
                record(
                    display_name,
                    branch,
                    "DRY RUN",
                    f"would push {_plural(ahead, 'commit')} to {upstream} ({repo_slug})",
                    "pushed",
                    "cyan",
                )
                continue

            push_res = git_runner(repo_dir, ["push", remote_name, branch])
            if push_res.returncode != 0:
                record(
                    display_name,
                    branch,
                    "ERROR",
                    f"git push failed to {upstream}: {short_error(push_res.stderr, push_res.stdout)}",
                    "error",
                    "red",
                )
                continue

            record(
                display_name,
                branch,
                "PUSHED",
                f"pushed {_plural(ahead, 'commit')} to {upstream} ({repo_slug})",
                "pushed",
                "cyan",
            )

    return report
