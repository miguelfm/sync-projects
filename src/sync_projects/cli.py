"""Command-line interface for sync-projects."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys
from typing import Callable, Mapping, Sequence, TextIO

from . import __version__
from .config import ConfigError, resolve_settings
from .git_ops import GitHubRepo, GitResult, parse_github_url, run_git
from .syncer import (
    VALID_ACTIONS,
    RepoResult,
    list_subdirectories,
    match_dir_name,
    normalize_repo_filter,
    sync_workspace,
)


_ANSI_CODES: dict[str, str] = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[90m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "cyan": "\033[36m",
    "white": "\033[97m",
}

_MODE_LABELS: dict[str, str] = {
    "sync": "safe bidirectional sync",
    "status": "status check only",
    "pull": "fast-forward pull only",
    "push": "owned-repo push only",
}


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _enable_windows_ansi() -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        enable_vt = 0x0004
        if not (mode.value & enable_vt):
            if not kernel32.SetConsoleMode(handle, mode.value | enable_vt):
                return False
        return True
    except Exception:
        return False


class Styler:
    """Minimal ANSI terminal styler respecting NO_COLOR and TTY detection."""

    def __init__(self, *, enabled: bool) -> None:
        self.enabled = enabled

    def paint(self, text: str, color: str) -> str:
        if not self.enabled or color not in _ANSI_CODES:
            return text
        return f"{_ANSI_CODES[color]}{text}{_ANSI_CODES['reset']}"


def _should_use_color(
    stream: TextIO,
    *,
    no_color_flag: bool,
    env: Mapping[str, str],
) -> bool:
    if no_color_flag or env.get("NO_COLOR"):
        return False
    if env.get("TERM", "").lower() == "dumb":
        return False
    try:
        if not stream.isatty():
            return False
    except OSError:
        return False
    return _enable_windows_ansi()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync-projects",
        description=(
            "Safely synchronize GitHub Git repositories inside a projects directory.\n\n"
            "Safety guarantees:\n"
            "  * Never auto-commits or modifies uncommitted changes.\n"
            "  * Pulls strictly with fast-forward (git merge --ff-only).\n"
            "  * Pushes only committed changes on clean, owned GitHub repos with\n"
            "    matching local and upstream branch names.\n"
            "  * Skips dirty, diverged, detached HEAD, unborn, upstream-less, and\n"
            "    in-progress merge/rebase repositories.\n"
            "  * Deduplicates git fetch across git worktrees."
        ),
        epilog=(
            "Actions:\n"
            "  sync      (default) Fetch + fast-forward pull + push owned clean repos\n"
            "  status    Fetch and report repository status without modifying anything\n"
            "  pull      Fetch + fast-forward pull only (never pushes)\n"
            "  push      Fetch + push owned clean repos only (never pulls)\n"
            "  help      Show this help message and exit\n\n"
            "Examples:\n"
            "  sync-projects\n"
            "  sync-projects status\n"
            "  sync-projects my-repo\n"
            "  sync-projects pull 'daw-*'\n"
            "  sync-projects --dry-run --owner alice\n"
            "  sync-projects status ."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "targets",
        nargs="*",
        metavar="[ACTION] [REPO ...]",
        help="Optional action (sync, status, pull, push, help) and/or repository filters.",
    )
    parser.add_argument(
        "-p",
        "--path",
        default=None,
        help="Projects directory (default: config/env or ~/Projects).",
    )
    parser.add_argument(
        "-o",
        "--owner",
        action="append",
        default=None,
        help="GitHub owner allowed for push (repeatable or comma-separated).",
    )
    parser.add_argument(
        "-r",
        "--repo",
        action="append",
        default=None,
        dest="repos",
        help="Filter by folder name or glob pattern (repeatable).",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to a TOML configuration file.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Simulate sync actions without changing branches or pushing.",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="Skip git fetch and inspect local refs only.",
    )
    parser.add_argument(
        "--show-non-git",
        action="store_true",
        help="List subdirectories that are not Git repositories.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _parse_args(parser: argparse.ArgumentParser, argv: Sequence[str] | None) -> argparse.Namespace:
    # parse_intermixed_args allows options after positional targets, e.g. `sync-projects my-repo -n`
    return parser.parse_intermixed_args(argv)


def _resolve_action_and_filters(
    targets: Sequence[str],
    explicit_repos: Sequence[str] | None,
    *,
    projects_root: Path,
    cwd: Path,
) -> tuple[str, list[str]]:
    """Determine ``(action, normalized_filters)`` from positional targets and ``--repo`` flags."""
    raw_targets = list(targets)
    extra_repos = list(explicit_repos or ())

    if not raw_targets:
        action = "sync"
        repo_tokens = extra_repos
    else:
        first = raw_targets[0].strip()
        first_lower = first.lower()
        if first_lower == "help":
            return ("help", [])
        if first_lower in VALID_ACTIONS:
            action = first_lower
            repo_tokens = raw_targets[1:] + extra_repos
        else:
            candidate = normalize_repo_filter(first, projects_root, cwd=cwd)
            all_dirs = list_subdirectories(projects_root)
            matches_any = bool(candidate) and any(
                match_dir_name(d.name, candidate) for d in all_dirs
            )
            # Also treat `.` pointing to projects_root itself as `sync` of all repos
            resolved_is_root = (
                not candidate
                and first in (".", "./", ".\\")
                and cwd.resolve() == projects_root.resolve()
            )
            if matches_any or resolved_is_root:
                action = "sync"
                repo_tokens = ([candidate] if candidate else []) + raw_targets[1:] + extra_repos
            else:
                raise ValueError(
                    f"'{first}' is not a valid action (sync, status, pull, push, help) "
                    f"and does not match any directory in '{projects_root}'."
                )

    normalized: list[str] = []
    for token in repo_tokens:
        norm = normalize_repo_filter(token, projects_root, cwd=cwd)
        if norm:
            normalized.append(norm)
    return (action, normalized)


def format_result_line(item: RepoResult, styler: Styler) -> str:
    status_col = styler.paint(f"[{item.status:<11}]", item.color)
    branch_tag = f" ({item.branch})" if item.branch else ""
    name_col = styler.paint(f"{item.name}{branch_tag}", "white")
    if item.detail:
        detail_col = styler.paint(f" - {item.detail}", "dim")
        return f"{status_col} {name_col}{detail_col}"
    return f"{status_col} {name_col}"


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    home: Path | None = None,
    platform: str = sys.platform,
    git_runner: Callable[[Path | None, Sequence[str]], GitResult] = run_git,
    url_parser: Callable[[str | None], GitHubRepo | None] = parse_github_url,
) -> int:
    """CLI entry point returning a process exit code."""
    if stdout is None and stderr is None:
        _configure_stdio()
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    effective_env = os.environ if env is None else env
    effective_cwd = Path.cwd() if cwd is None else cwd

    parser = build_parser()
    try:
        ns = _parse_args(parser, argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if ns.targets and ns.targets[0].strip().lower() == "help":
        parser.print_help(out)
        return 0

    styler = Styler(
        enabled=_should_use_color(out, no_color_flag=ns.no_color, env=effective_env)
    )

    if git_runner is run_git and shutil.which("git") is None:
        print(styler.paint("Error: 'git' was not found in PATH.", "red"), file=err)
        return 1

    try:
        settings = resolve_settings(
            cli_path=ns.path,
            cli_owners=ns.owner,
            cli_config=ns.config,
            env=effective_env,
            platform=platform,
            home=home,
            git_runner=git_runner,
        )
    except ConfigError as exc:
        print(styler.paint(f"Error: {exc}", "red"), file=err)
        return 2

    if not settings.projects_path.is_dir():
        print(
            styler.paint(
                f"Error: directory '{settings.projects_path}' does not exist.", "red"
            ),
            file=err,
        )
        return 1

    projects_root = settings.projects_path.resolve()

    try:
        action, filters = _resolve_action_and_filters(
            ns.targets,
            ns.repos,
            projects_root=projects_root,
            cwd=effective_cwd,
        )
    except ValueError as exc:
        print(styler.paint(f"Error: {exc}", "red"), file=err)
        return 2

    if action == "help":
        parser.print_help(out)
        return 0

    mode_label = _MODE_LABELS[action]
    if ns.dry_run and action != "status":
        mode_label += " [DRY RUN]"
    if ns.no_fetch:
        mode_label += " [NO FETCH]"

    if settings.owners:
        owners_label = ", ".join(f"github.com/{o}/*" for o in settings.owners)
    else:
        owners_label = "none (read-only; set --owner, SYNC_PROJECTS_OWNER, or config.toml)"

    print("", file=out)
    print(styler.paint(f"== sync-projects :: {projects_root} ==", "cyan"), file=out)
    print(
        styler.paint(f"Mode: {mode_label} | Push allowed: {owners_label}", "dim"),
        file=out,
    )
    print("", file=out)

    # Emit unmatched pattern warnings before repo lines for clarity
    all_dirs = list_subdirectories(projects_root)
    for pattern in filters:
        if not any(match_dir_name(d.name, pattern) for d in all_dirs):
            print(
                styler.paint(
                    f"Warning: no directory matches '{pattern}' in '{projects_root}'.",
                    "yellow",
                ),
                file=out,
            )

    def emit_result(item: RepoResult) -> None:
        print(format_result_line(item, styler), file=out, flush=True)

    report = sync_workspace(
        projects_root=projects_root,
        action=action,
        filters=filters,
        owners=settings.owners,
        dry_run=ns.dry_run,
        no_fetch=ns.no_fetch,
        on_result=emit_result,
        git_runner=git_runner,
        url_parser=url_parser,
    )

    if not report.results:
        if filters and report.non_git_dirs:
            names = ", ".join(d.name for d in report.non_git_dirs)
            print(
                styler.paint(
                    f"The selected folder(s) are not Git repositories: {names}",
                    "yellow",
                ),
                file=out,
            )
            return 1
        if filters:
            joined = ", ".join(filters)
            print(
                styler.paint(
                    f"No Git repositories matched '{joined}' in '{projects_root}'.",
                    "yellow",
                ),
                file=out,
            )
            return 1
        print(
            styler.paint(f"No Git repositories found in '{projects_root}'.", "yellow"),
            file=out,
        )
        return 0

    if ns.show_non_git and report.non_git_dirs:
        print("", file=out)
        print(styler.paint("Non-Git folders (ignored):", "dim"), file=out)
        for d in report.non_git_dirs:
            print(styler.paint(f"  - {d.name}", "dim"), file=out)

    count_uptodate = report.count("uptodate")
    count_updated = report.count("updated")
    count_pushed = report.count("pushed")
    count_attention = report.count("attention")
    count_skipped = report.count("skipped")
    count_errors = report.count("error")

    print("", file=out)
    if ns.dry_run and action != "status":
        summary = (
            f"Summary (dry run): {count_uptodate} up to date | "
            f"{count_updated} would update | {count_pushed} would push | "
            f"{count_attention} need attention | {count_errors} errors"
        )
    else:
        summary = (
            f"Summary: {count_uptodate} up to date | "
            f"{count_updated} updated | {count_pushed} pushed | "
            f"{count_attention} need attention | {count_errors} errors"
        )
    print(styler.paint(summary, "cyan"), file=out)

    if report.non_git_dirs and not ns.show_non_git:
        n = len(report.non_git_dirs)
        noun = "folder" if n == 1 else "folders"
        print(
            styler.paint(
                f"Note: {n} non-Git {noun} ignored (use --show-non-git to list).",
                "dim",
            ),
            file=out,
        )
    if count_skipped > 0:
        noun = "repository" if count_skipped == 1 else "repositories"
        print(
            styler.paint(
                f"Note: {count_skipped} non-GitHub {noun} ignored.",
                "dim",
            ),
            file=out,
        )
    print("", file=out)

    return report.exit_code
