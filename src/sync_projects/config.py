"""Configuration discovery and precedence handling for sync-projects."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
import tomllib
from typing import Any, Callable, Mapping, Sequence

from .git_ops import GitResult, run_git


class ConfigError(Exception):
    """Raised when configuration cannot be read or validated."""


@dataclass(frozen=True)
class ResolvedSettings:
    """Effective runtime settings after merging CLI, env, config file, and git config."""

    projects_path: Path
    owners: tuple[str, ...]
    config_file: Path | None


def parse_owners(values: Sequence[str] | str | None) -> tuple[str, ...]:
    """Normalize one or more owner strings (splitting commas, deduplicating case-insensitively)."""
    if values is None:
        return ()
    raw_items: list[str]
    if isinstance(values, str):
        raw_items = [values]
    elif isinstance(values, Sequence):
        raw_items = []
        for item in values:
            if not isinstance(item, str):
                raise ConfigError("Owner entries must be strings.")
            raw_items.append(item)
    else:
        raise ConfigError("Owner configuration must be a string or a list of strings.")

    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        for part in item.split(","):
            cleaned = part.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
    return tuple(result)


def default_config_candidates(
    env: Mapping[str, str] | None = None,
    *,
    platform: str = sys.platform,
    home: Path | None = None,
) -> tuple[list[Path], bool]:
    """Return ``(candidate_paths, is_explicit)`` for locating ``config.toml``."""
    effective_env = os.environ if env is None else env
    home_dir = Path.home() if home is None else home

    env_config = effective_env.get("SYNC_PROJECTS_CONFIG", "").strip()
    if env_config:
        return ([Path(env_config).expanduser()], True)

    candidates: list[Path] = []
    if platform == "win32":
        appdata = effective_env.get("APPDATA", "").strip()
        if appdata:
            candidates.append(Path(appdata) / "sync-projects" / "config.toml")
        candidates.append(home_dir / ".config" / "sync-projects" / "config.toml")
    else:
        xdg = effective_env.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else (home_dir / ".config")
        candidates.append(base / "sync-projects" / "config.toml")

    return (candidates, False)


def load_config_file(
    cli_config: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str = sys.platform,
    home: Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Load TOML config from CLI flag, env var, or default user config directory."""
    if cli_config:
        path = Path(cli_config).expanduser()
        return (_read_toml(path), path)

    candidates, explicit = default_config_candidates(env, platform=platform, home=home)
    for candidate in candidates:
        if candidate.is_file():
            return (_read_toml(candidate), candidate)

    if explicit:
        raise ConfigError(f"Configuration file not found: {candidates[0]}")
    return ({}, None)


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to read config '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Invalid TOML root in '{path}'.")
    return data


def _git_config_values(
    key: str,
    *,
    get_all: bool = False,
    git_runner: Callable[[Path | None, Sequence[str]], GitResult] = run_git,
) -> list[str]:
    flag = "--get-all" if get_all else "--get"
    res = git_runner(None, ["config", flag, key])
    if res.returncode != 0 or not res.stdout:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def resolve_settings(
    *,
    cli_path: str | None = None,
    cli_owners: Sequence[str] | None = None,
    cli_config: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str = sys.platform,
    home: Path | None = None,
    git_runner: Callable[[Path | None, Sequence[str]], GitResult] = run_git,
) -> ResolvedSettings:
    """Resolve effective projects path and allowed push owners.

    Precedence for projects path:
      1. ``--path`` CLI flag
      2. ``SYNC_PROJECTS_PATH`` environment variable
      3. ``path`` in ``config.toml``
      4. ``git config --get sync-projects.path``
      5. ``~/Projects``

    Precedence for allowed push owners:
      1. ``--owner`` CLI flag(s)
      2. ``SYNC_PROJECTS_OWNER`` environment variable
      3. ``owners`` / ``owner`` in ``config.toml``
      4. ``git config --get-all sync-projects.owner``
      5. ``git config --get github.user``
      6. Empty (safe read-only push mode)
    """
    effective_env = os.environ if env is None else env
    home_dir = Path.home() if home is None else home

    cfg, cfg_path = load_config_file(
        cli_config, env=effective_env, platform=platform, home=home_dir
    )

    # 1. Projects path
    raw_path: str | None = None
    if cli_path is not None and cli_path.strip():
        raw_path = cli_path.strip()
    elif effective_env.get("SYNC_PROJECTS_PATH", "").strip():
        raw_path = effective_env["SYNC_PROJECTS_PATH"].strip()
    elif "path" in cfg:
        cfg_p = cfg["path"]
        if not isinstance(cfg_p, str) or not cfg_p.strip():
            raise ConfigError(f"'path' in '{cfg_path}' must be a non-empty string.")
        raw_path = cfg_p.strip()
    else:
        git_paths = _git_config_values("sync-projects.path", git_runner=git_runner)
        if git_paths:
            raw_path = git_paths[0]

    if raw_path is not None:
        expanded = Path(os.path.expandvars(raw_path)).expanduser()
        if raw_path.startswith("~") and home is not None:
            # Allow deterministic home override in tests
            tail = raw_path[1:].lstrip("/\\")
            expanded = home_dir / tail if tail else home_dir
        projects_path = expanded
    else:
        projects_path = home_dir / "Projects"

    # 2. Allowed push owners
    owners: tuple[str, ...] = ()
    if cli_owners:
        owners = parse_owners(cli_owners)
    elif "SYNC_PROJECTS_OWNER" in effective_env and effective_env["SYNC_PROJECTS_OWNER"].strip():
        owners = parse_owners(effective_env["SYNC_PROJECTS_OWNER"])
    elif "owners" in cfg or "owner" in cfg:
        combined: list[str] = []
        if "owner" in cfg:
            combined.extend(parse_owners(cfg["owner"]))
        if "owners" in cfg:
            combined.extend(parse_owners(cfg["owners"]))
        owners = parse_owners(combined)
    else:
        git_owners = _git_config_values(
            "sync-projects.owner", get_all=True, git_runner=git_runner
        )
        if git_owners:
            owners = parse_owners(git_owners)
        else:
            gh_user = _git_config_values("github.user", git_runner=git_runner)
            if gh_user:
                owners = parse_owners(gh_user)

    return ResolvedSettings(
        projects_path=projects_path,
        owners=owners,
        config_file=cfg_path,
    )
