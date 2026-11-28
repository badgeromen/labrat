# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Record which commit an image is built from, for the app's footer.

An image has no ``.git``, so the image workflows run this before
``docker build``; it writes ``src/labrat/_build.json`` (git-ignored, and
packaged with the app), which ``labrat.build`` reads::

    python scripts/write_build_info.py --repository-url "$SERVER/$OWNER/$REPO"

The checkout needs its tags (``fetch-depth: 0``) so the development count
since the last ``v*`` tag is right. The repository URL is the forge the
image is built on, so the footer's commit link points there.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from labrat import release_version  # noqa: E402  # After the path above.
from labrat.build import BUILD_FILE, describe  # noqa: E402


def git(*args: str) -> str:
    """Run git in the repository and return its output.

    Args:
        *args: git arguments.

    Returns:
        str: Standard output, stripped.
    """
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def main(argv: list[str] | None = None) -> int:
    """Write the build file and print the version it records.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        int: 0 on success.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repository-url", required=True,
                        help="the repository's web address, such as https://github.com/owner/repo")
    args = parser.parse_args(argv)
    record = {
        "describe": git("describe", "--tags", "--match", "v*", "--long", "--always", "--abbrev=8"),
        "commit": git("rev-parse", "HEAD"),
        "subject": git("log", "-1", "--format=%s"),
        "repository_url": args.repository_url.rstrip("/"),
    }
    BUILD_FILE.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    build = describe(release_version(), record["describe"], subject=record["subject"],
                     commit=record["commit"], repository_url=record["repository_url"])
    print(f"build: {build.version} ({build.commit_url})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
