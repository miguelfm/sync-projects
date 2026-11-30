#!/usr/bin/env python3
"""Cross-platform zero-dependency installer for sync-projects.

Installs a lightweight launcher pointing directly to this clone so updates pulled
into the repository take effect immediately:
  - Linux / macOS: ~/.local/bin/sync-projects
  - Windows:       %USERPROFILE%\\.local\\bin\\sync-projects.cmd (+ User PATH)
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys


POSIX_MARKER = "# Managed by sync-projects install.py"
WIN_MARKER = "rem Managed by sync-projects install.py"


def default_bin_dir(*, platform: str = sys.platform, home: Path | None = None) -> Path:
    base = Path.home() if home is None else home
    if platform == "win32":
        profile = os.environ.get("USERPROFILE", "").strip()
        if profile and home is None:
            base = Path(profile)
        return base / ".local" / "bin"
    return base / ".local" / "bin"


def launcher_path(bin_dir: Path, *, platform: str = sys.platform) -> Path:
    filename = "sync-projects.cmd" if platform == "win32" else "sync-projects"
    return bin_dir / filename


def _is_managed(target: Path, marker: str) -> bool:
    if target.is_symlink() or not target.is_file():
        return False
    try:
        return marker in target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _ensure_windows_user_path(bin_dir: Path) -> bool:
    """Add ``bin_dir`` to Windows User PATH if missing. Returns True if modified."""
    import ctypes
    import winreg  # type: ignore[import-not-found]

    resolved = str(bin_dir.resolve())
    norm_target = resolved.rstrip("\\/").lower()

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_READ | winreg.KEY_SET_VALUE,
    ) as key:
        try:
            current_path, reg_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current_path, reg_type = "", winreg.REG_EXPAND_SZ

        entries = [entry for entry in current_path.split(";") if entry.strip()]
        normalized = [entry.strip().rstrip("\\/").lower() for entry in entries]
        if norm_target in normalized:
            return False

        new_path = ";".join([*entries, resolved])
        winreg.SetValueEx(key, "Path", 0, reg_type, new_path)

    # Notify running shells/Explorer that user environment changed
    hwnd_broadcast = 0xFFFF
    wm_settingchange = 0x001A
    smto_abortifhung = 0x0002
    ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
        hwnd_broadcast, wm_settingchange, 0, "Environment", smto_abortifhung, 2000, None
    )
    return True


def install_launcher(
    *,
    repo_root: Path,
    bin_dir: Path,
    force: bool = False,
    update_path: bool = True,
    platform: str = sys.platform,
    python_exe: str = sys.executable,
) -> tuple[Path, bool]:
    """Install the OS-appropriate launcher. Returns ``(target_path, path_updated)``."""
    src_dir = (repo_root / "src").resolve()
    direct_script = (repo_root / "sync-projects.py").resolve()
    if not (src_dir / "sync_projects" / "cli.py").is_file() or not direct_script.is_file():
        raise RuntimeError(f"Expected sync-projects source tree under '{repo_root}'.")

    bin_dir.mkdir(parents=True, exist_ok=True)
    target = launcher_path(bin_dir, platform=platform)
    marker = WIN_MARKER if platform == "win32" else POSIX_MARKER

    if (target.exists() or target.is_symlink()) and not _is_managed(target, marker):
        if not force:
            raise RuntimeError(
                f"An existing unmanaged command was found at '{target}'. "
                "Re-run with --force to replace it."
            )
        target.unlink()

    if platform == "win32":
        content = (
            "@echo off\r\n"
            f"{WIN_MARKER}\r\n"
            f'if exist "{python_exe}" (\r\n'
            f'    "{python_exe}" "{direct_script}" %*\r\n'
            "    exit /b %ERRORLEVEL%\r\n"
            ")\r\n"
            f'python "{direct_script}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
        target.write_bytes(content.encode("utf-8"))
        path_updated = False
        if update_path and sys.platform == "win32":
            path_updated = _ensure_windows_user_path(bin_dir)
        return (target, path_updated)

    content = (
        "#!/usr/bin/env python3\n"
        f"{POSIX_MARKER}\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"sys.path.insert(0, {str(src_dir)!r})\n"
        "from sync_projects.cli import main\n"
        "raise SystemExit(main())\n"
    )
    target.write_text(content, encoding="utf-8", newline="\n")
    target.chmod(0o755)
    return (target, False)


def remove_launcher(
    *,
    bin_dir: Path,
    force: bool = False,
    platform: str = sys.platform,
) -> Path | None:
    """Remove a previously installed launcher. Returns removed path or None if absent."""
    target = launcher_path(bin_dir, platform=platform)
    marker = WIN_MARKER if platform == "win32" else POSIX_MARKER
    if not target.exists() and not target.is_symlink():
        return None
    if not _is_managed(target, marker) and not force:
        raise RuntimeError(
            f"Refusing to remove unmanaged file '{target}' (use --force to override)."
        )
    target.unlink()
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install or remove the sync-projects command launcher."
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        default=None,
        help="Target directory for the launcher (default: ~/.local/bin).",
    )
    parser.add_argument(
        "--remove",
        "--uninstall",
        action="store_true",
        dest="remove",
        help="Remove the installed launcher.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite or remove an existing unmanaged file with the same name.",
    )
    parser.add_argument(
        "--no-path",
        action="store_true",
        help="On Windows, do not modify the User PATH environment variable.",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent
    bin_dir = (args.bin_dir or default_bin_dir()).expanduser().resolve()

    try:
        if args.remove:
            removed = remove_launcher(bin_dir=bin_dir, force=args.force)
            if removed is None:
                print(f"Nothing to remove in {bin_dir}.")
            else:
                print(f"Removed: {removed}")
            return 0

        target, path_updated = install_launcher(
            repo_root=repo_root,
            bin_dir=bin_dir,
            force=args.force,
            update_path=not args.no_path,
        )
    except (OSError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Installed: {target}")
    if path_updated:
        print(f"Added '{bin_dir}' to your Windows User PATH. Open a new terminal to use it.")
    elif sys.platform != "win32":
        path_entries = [
            os.path.normpath(os.path.expanduser(p))
            for p in os.environ.get("PATH", "").split(os.pathsep)
            if p
        ]
        if str(bin_dir) not in path_entries:
            print(f"Note: add '{bin_dir}' to your PATH to run 'sync-projects' from anywhere.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
