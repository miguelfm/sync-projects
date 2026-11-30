# sync-projects

[![CI](https://github.com/miguelfm/sync-projects/actions/workflows/ci.yml/badge.svg)](https://github.com/miguelfm/sync-projects/actions/workflows/ci.yml)

Safe, zero-dependency, cross-platform CLI for synchronizing local GitHub Git repositories inside a projects directory on **Linux, Windows, and macOS**.

`sync-projects` scans the subdirectories of your projects folder (default: `~/Projects`), inspects every Git repository whose remote points to GitHub (including `git worktree` checkouts), and keeps clean branches in sync under strict safety guarantees.

## Safety guarantees

- **Never commits automatically** and never touches uncommitted or untracked files.
- **Never force-pushes, rebases, or merges with conflicts.**
- **Fast-forward pull only:** downloads updates strictly with `git merge --ff-only` after `git fetch --prune`.
- **Owned-repository push only:** pushes committed work only when the push remote belongs to an explicitly configured GitHub owner, the working tree is clean, and the local branch name matches the upstream tracking branch (`<remote>/<branch>`).
- **Third-party and unconfigured safety:** third-party GitHub repositories are never pushed (fetch/fast-forward pull only). If no allowed owner is configured, pushing stays disabled.
- **Automatic skip on risky states:** skips and clearly reports dirty trees, diverged branches, detached `HEAD`, unborn repositories, missing or pruned upstreams, and in-progress operations (`merge`, `rebase`, `cherry-pick`, `revert`, `bisect`).
- **Worktree-aware:** detects `git worktree` checkouts and deduplicates `git fetch --prune` per shared `.git` common directory + remote.
- **Non-interactive & Windows-safe:** sets `GIT_TERMINAL_PROMPT=0` so Git never hangs waiting for prompts, and safely falls back `HOME` to `USERPROFILE` on Windows domain environments where `HOME` points to a mapped network drive without `.gitconfig`.

## Requirements

- Python **3.11+** (standard library only — zero external dependencies)
- Git in `PATH`

## Installation

### Option 1: Direct clone + launcher (recommended)

Clone the repository inside your projects directory so `sync-projects` keeps itself up to date alongside your other projects:

```bash
git clone https://github.com/miguelfm/sync-projects.git ~/Projects/sync-projects
python3 ~/Projects/sync-projects/install.py
```

On Windows (PowerShell or CMD):

```powershell
git clone https://github.com/miguelfm/sync-projects.git "$env:USERPROFILE\Projects\sync-projects"
python "$env:USERPROFILE\Projects\sync-projects\install.py"
```

What `install.py` does:
- **Linux / macOS:** creates `~/.local/bin/sync-projects` pointing directly to your clone.
- **Windows:** creates `%USERPROFILE%\.local\bin\sync-projects.cmd` pointing directly to your clone and adds `%USERPROFILE%\.local\bin` to your User `PATH` if not already present.

Useful installer flags:
- `--force` — replace an existing unmanaged launcher with the same name.
- `--bin-dir DIR` — install into a custom directory.
- `--remove` — uninstall the managed launcher.

### Option 2: `pipx` / `uv tool` / `pip`

```bash
pipx install git+https://github.com/miguelfm/sync-projects.git
# or
uv tool install git+https://github.com/miguelfm/sync-projects.git
```

### Option 3: Run directly without installing

```bash
python3 sync-projects.py status
```

## Configuration

To allow `sync-projects` to push your own clean repositories (instead of staying in read-only pull mode), configure your GitHub username(s) in any of these ways (ordered by precedence):

1. **CLI flag:** `--owner alice` (repeatable or comma-separated: `--owner alice,my-org`)
2. **Environment variable:** `SYNC_PROJECTS_OWNER=alice` (or `alice,my-org`)
3. **Config file (`config.toml`):**
   - Linux / macOS: `~/.config/sync-projects/config.toml` (or `$XDG_CONFIG_HOME/sync-projects/config.toml`)
   - Windows: `%APPDATA%\sync-projects\config.toml` or `%USERPROFILE%\.config\sync-projects\config.toml`

   ```toml
   # Directory containing your Git repositories (default: ~/Projects)
   path = "~/Projects"

   # GitHub owner(s) allowed for automatic push (string or list)
   owner = "your-github-username"
   # owners = ["your-github-username", "your-org"]
   ```
4. **Git config:**
   ```bash
   git config --global sync-projects.owner your-github-username
   # Optional custom projects path:
   git config --global sync-projects.path ~/Projects
   ```
   *(If `sync-projects.owner` is unset, `github.user` is also checked.)*

Projects directory precedence: `--path` > `SYNC_PROJECTS_PATH` > `config.toml` (`path`) > `git config sync-projects.path` > `~/Projects`.

## Usage

```text
sync-projects [ACTION] [REPO ...] [OPTIONS]
sync-projects <REPO ...> [OPTIONS]
```

### Actions

| Action | Description |
|---|---|
| `sync` *(default)* | Fetch + fast-forward pull + push committed work on owned clean repos |
| `status` | Fetch and inspect status without modifying branches or pushing |
| `pull` | Fetch + fast-forward pull only (never pushes) |
| `push` | Fetch + push committed work on owned clean repos only (never pulls) |
| `help` | Show usage information |

### Options

| Option | Description |
|---|---|
| `-n`, `--dry-run` | Simulate actions without modifying branches or pushing |
| `-p`, `--path DIR` | Override the projects directory |
| `-o`, `--owner USER` | GitHub owner allowed for push (repeatable / comma-separated) |
| `-r`, `--repo PATTERN` | Filter by directory name or glob pattern (repeatable) |
| `-c`, `--config FILE` | Explicit path to a TOML configuration file |
| `--no-fetch` | Skip `git fetch` and inspect local tracking refs only |
| `--show-non-git` | List subdirectories that are not Git repositories |
| `--no-color` | Disable ANSI colors (also respects `NO_COLOR`) |
| `-V`, `--version` | Show version and exit |

### Examples

```bash
# Bidirectional safe sync of all repos in ~/Projects
sync-projects

# Check status without changing anything
sync-projects status

# Preview what sync would do
sync-projects --dry-run

# Sync a single repository (folder name, relative path, or `.` from inside a repo)
sync-projects my-app
sync-projects .

# Pull only repositories matching a glob pattern
sync-projects pull 'daw-*'

# Check status of specific repos without contacting GitHub
sync-projects status my-app other-app --no-fetch

# Sync a different directory with an explicit push owner
sync-projects --path ~/work --owner my-org
```

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Completed without errors (repos needing manual attention are reported without failing) |
| `1` | One or more Git operations failed, `git` is missing, projects directory does not exist, or explicit filters matched no Git repositories |
| `2` | Invalid CLI arguments, unknown action, or invalid configuration file |

## Development

Run the full unit and integration test suite (uses temporary local bare Git repositories — no network access required):

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
