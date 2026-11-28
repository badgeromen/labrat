# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Identify the running build: its version, commit, pull request, and link.

A release shows its plain version (``0.5.5``). A build between releases shows
a PEP 440 development version, ``0.5.5.dev10+gbf44259``: the release being
built, the number of commits since the last ``v*`` tag, and the commit. A
development version sorts before its release, and every build differs.

The build is read from, in order:

1. ``_build.json`` beside this module, which an image build writes with
   ``scripts/write_build_info.py`` (an image has no ``.git``);
2. the git checkout this package runs from, when there is one;
3. neither: the plain release, with no commit or link.

The link points at the commit on the forge the build came from: the CI
server for an image, the checkout's ``origin`` remote otherwise. No address
is written into the source.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from typing import Any

BUILD_FILE = Path(__file__).with_name("_build.json")
CHECKOUT = Path(__file__).resolve().parents[2]
_PULL = re.compile(r"\(#(\d+)\)")
_DESCRIBE = re.compile(r"^v?(?P<tag>.+)-(?P<count>\d+)-g(?P<sha>[0-9a-f]+)$")


@dataclass(frozen=True)
class Build:
    """What is running.

    Attributes:
        version: The full version, such as ``0.5.5`` or ``0.5.5.dev10+gbf44259``.
        release: The release it builds toward, from the package metadata.
        commit: The full commit hash, or None when unknown.
        pull: The pull request whose merge made this commit, or None.
        commit_url: The commit's page on its forge, or None.
    """

    version: str
    release: str
    commit: str | None = None
    pull: int | None = None
    commit_url: str | None = None


def web_url(remote: str) -> str | None:
    """Turn a git remote into the repository's web address.

    Handles ``https://`` remotes (dropping any credentials), ``ssh://``
    remotes (dropping the user and the SSH port), and ``user@host:path``.

    Args:
        remote: A git remote URL.

    Returns:
        str | None: Such as ``https://forge.example/owner/repo``, or None
            for a remote this does not recognize (a local path, say).
    """
    remote = remote.strip()
    if match := re.match(r"^https?://(?:[^@/]+@)?(?P<rest>[^/]+/.+)$", remote):
        rest = match["rest"]
    elif match := re.match(r"^ssh://(?:[^@/]+@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.+)$", remote):
        rest = f"{match['host']}/{match['path']}"
    elif match := re.match(r"^(?:[^@/]+@)?(?P<host>[^/:]+):(?P<path>[^/].+)$", remote):
        rest = f"{match['host']}/{match['path']}"
    else:
        return None
    rest = rest.removesuffix("/").removesuffix(".git")
    return f"https://{rest}" if rest.count("/") >= 2 else None


def describe(release: str, described: str, *, subject: str = "", dirty: bool = False,
             commit: str | None = None, repository_url: str | None = None) -> Build:
    """Build a :class:`Build` from ``git describe --long`` output.

    Args:
        release: The release version from the package metadata.
        described: ``git describe --tags --match 'v*' --long`` output, such as
            ``v0.5.4-10-gbf44259``; a bare hash when no tag is reachable.
        subject: The commit's subject; a ``(#N)`` in it names the pull request.
        dirty: True when the working tree has uncommitted changes.
        commit: The full commit hash; defaults to the hash in ``described``.
        repository_url: The repository's web address, for the commit link.

    Returns:
        Build: The running build.
    """
    match = _DESCRIBE.match(described.strip())
    sha = match["sha"] if match else described.strip()
    if not re.fullmatch(r"[0-9a-f]{4,40}", sha):
        return Build(release, release)
    local = f"g{sha[:8]}" + (".dirty" if dirty else "")
    if match and match["count"] == "0" and match["tag"] == release and not dirty:
        version = release
    elif match:
        version = f"{release}.dev{match['count']}+{local}"
    else:
        version = f"{release}+{local}"
    full = commit or sha
    pull = _PULL.search(subject)
    url = f"{repository_url.rstrip('/')}/commit/{full}" if repository_url else None
    return Build(version, release, full, int(pull[1]) if pull else None, url)


def _git(*args: str) -> str:
    """Run git in the checkout and return its output.

    Args:
        *args: git arguments.

    Returns:
        str: Standard output, stripped.

    Raises:
        OSError: git is missing.
        subprocess.CalledProcessError: git failed.
        subprocess.TimeoutExpired: git hung.
    """
    return subprocess.run(["git", "-C", str(CHECKOUT), *args], capture_output=True, text=True,
                          check=True, timeout=5).stdout.strip()


def from_git(release: str) -> Build | None:
    """Read the build from the git checkout this package runs from.

    Args:
        release: The release version from the package metadata.

    Returns:
        Build | None: The build, or None outside a checkout or without git.
    """
    if not (CHECKOUT / ".git").exists():
        return None
    try:
        described = _git("describe", "--tags", "--match", "v*", "--long", "--always", "--abbrev=8")
        commit = _git("rev-parse", "HEAD")
        subject = _git("log", "-1", "--format=%s")
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
        try:
            repository = web_url(_git("remote", "get-url", "origin"))
        except subprocess.CalledProcessError:
            repository = None
    except (OSError, subprocess.SubprocessError):
        return None
    return describe(release, described, subject=subject, dirty=dirty, commit=commit, repository_url=repository)


def from_file(release: str, path: Path = BUILD_FILE) -> Build | None:
    """Read the build an image recorded in ``_build.json``.

    Args:
        release: The release version from the package metadata.
        path: The file (``BUILD_FILE``).

    Returns:
        Build | None: The build, or None when there is no readable file.
    """
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("describe"), str):
        return None
    text = {key: data.get(key) if isinstance(data.get(key), str) else None
            for key in ("subject", "commit", "repository_url")}
    return describe(release, data["describe"], subject=text["subject"] or "", commit=text["commit"],
                    repository_url=text["repository_url"])


def current(release: str) -> Build:
    """Return the running build (see the module docstring for the order).

    Args:
        release: The release version from the package metadata.

    Returns:
        Build: The running build.
    """
    return from_file(release) or from_git(release) or Build(release, release)
