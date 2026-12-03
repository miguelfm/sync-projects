"""Discover repositories visible to the authenticated GitHub account."""

from __future__ import annotations

import http.client
import json
import re
from typing import Mapping, Sequence

from .git_ops import GitHubRepo, run_git


class DiscoveryError(Exception):
    """GitHub repository discovery could not complete."""


def _github_token(env: Mapping[str, str]) -> str:
    token = env.get("GH_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip()
    if token:
        return token

    credential = run_git(
        None,
        ["credential", "fill"],
        env={**env, "GCM_INTERACTIVE": "never"},
        input_text="protocol=https\nhost=github.com\n\n",
    )
    if credential.returncode == 0:
        for line in credential.stdout.splitlines():
            key, _, value = line.partition("=")
            if key == "password" and value:
                return value

    raise DiscoveryError(
        "No GitHub credential found. Sign in with your Git credential helper "
        "or set GH_TOKEN with repository metadata access."
    )


def discover_repositories(
    owners: Sequence[str], *, env: Mapping[str, str]
) -> list[GitHubRepo]:
    """List repositories for configured owners using GitHub's authenticated API."""
    allowed_owners = {owner.casefold() for owner in owners}
    token = _github_token(env)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "sync-projects",
    }
    connection = http.client.HTTPSConnection("api.github.com", timeout=15)
    repos: list[GitHubRepo] = []
    try:
        page = 1
        while True:
            connection.request("GET", f"/user/repos?per_page=100&page={page}", headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise DiscoveryError(f"GitHub repository listing returned HTTP {response.status}.")

            items = json.loads(response.read())
            for item in items:
                owner = item["owner"]["login"]
                name = item["name"]
                if owner.casefold() not in allowed_owners:
                    continue
                if not re.fullmatch(r"[a-zA-Z0-9-]+", owner):
                    raise ValueError("invalid GitHub owner")
                if name in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
                    raise ValueError("invalid GitHub repository name")
                repos.append(GitHubRepo(owner, name, f"https://github.com/{owner}/{name}.git"))

            if 'rel="next"' not in response.getheader("Link", ""):
                return repos
            page += 1
    except (OSError, http.client.HTTPException) as exc:
        raise DiscoveryError("Could not reach the GitHub repository API.") from exc
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DiscoveryError("Invalid response or credentials for the GitHub repository API.") from exc
    finally:
        connection.close()
