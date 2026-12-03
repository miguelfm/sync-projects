"""Git subprocess wrapper, GitHub URL parser, and repository inspection helpers."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping, Sequence


_GITHUB_URL_RE = re.compile(
    r"^(?i:https?://(?:[^/@]+@)?|ssh://(?:[^/@]+@)?|git@)"
    r"(?i:github\.com)(?::\d+)?[:/]"
    r"([^/]+)/([^/]+?)(?:\.git)?/?$"
)

_IN_PROGRESS_MARKERS: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "merge in progress"),
    ("rebase-merge", "rebase in progress"),
    ("rebase-apply", "rebase/am in progress"),
    ("CHERRY_PICK_HEAD", "cherry-pick in progress"),
    ("REVERT_HEAD", "revert in progress"),
    ("BISECT_LOG", "bisect in progress"),
)


@dataclass(frozen=True)
class GitResult:
    """Result of executing a git command."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class GitHubRepo:
    """Parsed owner and repository name from a GitHub remote URL."""

    owner: str
    repo: str
    url: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True)
class DirtySummary:
    """Summary of uncommitted changes reported by ``git status --porcelain=v1``."""

    is_dirty: bool
    tracked: int
    untracked: int
    text: str


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def build_git_env(
    base_env: Mapping[str, str] | None = None,
    *,
    platform: str = sys.platform,
) -> dict[str, str]:
    """Return a clean environment for invoking ``git`` non-interactively.

    On Windows domain environments, ``HOME`` is sometimes pointed to a mapped
    network drive (such as ``V:\\``) that lacks ``.gitconfig`` or is
    unreachable. When ``USERPROFILE`` is available and ``HOME`` is unset,
    unreachable, or lacks its own ``.gitconfig``, fall back to ``USERPROFILE``.
    """
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"

    if platform == "win32":
        userprofile = env.get("USERPROFILE", "").strip()
        if userprofile:
            profile_path = Path(userprofile)
            home = env.get("HOME", "").strip()
            if not home:
                env["HOME"] = userprofile
            else:
                home_path = Path(home)
                if not _safe_is_dir(home_path):
                    env["HOME"] = userprofile
                elif not _same_path(home_path, profile_path) and not _safe_exists(
                    home_path / ".gitconfig"
                ):
                    env["HOME"] = userprofile

    return env


def run_git(
    repo_dir: Path | None,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> GitResult:
    """Execute ``git`` and capture UTF-8 stdout/stderr without interactive prompts."""
    cmd: list[str] = ["git"]
    if repo_dir is not None:
        cmd.extend(["-C", str(repo_dir)])
    cmd.extend(args)

    kwargs: dict[str, object] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": build_git_env(env),
    }
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = subprocess.run(cmd, **kwargs)  # type: ignore[arg-type]
    return GitResult(
        returncode=proc.returncode,
        stdout=proc.stdout.rstrip("\r\n"),
        stderr=proc.stderr.rstrip("\r\n"),
    )


def parse_github_url(url: str | None) -> GitHubRepo | None:
    """Parse a GitHub HTTPS or SSH remote URL into a :class:`GitHubRepo`."""
    if not url:
        return None
    trimmed = url.strip()
    match = _GITHUB_URL_RE.match(trimmed)
    if not match:
        return None
    return GitHubRepo(owner=match.group(1), repo=match.group(2), url=trimmed)


def detect_in_progress_state(git_dir: Path) -> str | None:
    """Return a label if an incomplete Git operation is active in ``git_dir``."""
    for marker, label in _IN_PROGRESS_MARKERS:
        if _safe_exists(git_dir / marker):
            return label
    return None


def summarize_dirty(porcelain_output: str) -> DirtySummary:
    """Summarize ``git status --porcelain=v1`` output."""
    if not porcelain_output:
        return DirtySummary(is_dirty=False, tracked=0, untracked=0, text="")

    tracked = 0
    untracked = 0
    for line in porcelain_output.splitlines():
        if not line:
            continue
        if line.startswith("??"):
            untracked += 1
        else:
            tracked += 1

    parts: list[str] = []
    if tracked:
        parts.append("1 tracked change" if tracked == 1 else f"{tracked} tracked changes")
    if untracked:
        parts.append(
            "1 untracked file" if untracked == 1 else f"{untracked} untracked files"
        )

    return DirtySummary(
        is_dirty=(tracked > 0 or untracked > 0),
        tracked=tracked,
        untracked=untracked,
        text=", ".join(parts),
    )


def resolve_git_path(repo_dir: Path, raw_path: str) -> Path:
    """Resolve a path reported by ``git rev-parse`` against ``repo_dir``."""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate.resolve()
    return (repo_dir / candidate).resolve()


def short_error(stderr: str, stdout: str) -> str:
    """Extract the first non-empty line from git error output."""
    raw = stderr or stdout
    if not raw:
        return "unknown error"
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return "unknown error"
