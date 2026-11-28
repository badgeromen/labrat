# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check how the running build is named and linked in the footer."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from labrat import build
from labrat.build import Build, describe, from_file, web_url

import test_step4c as fixture

FORGE = "https://forge.example/owner/labrat"
SHA = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


class WebUrlTests(unittest.TestCase):
    """Remotes of every common shape become the repository's web address."""

    def test_remote_shapes(self):
        for remote in ("https://forge.example/owner/labrat.git", "https://user:token@forge.example/owner/labrat",
                       "ssh://git@forge.example:2222/owner/labrat.git", "git@forge.example:owner/labrat.git",
                       "https://forge.example/owner/labrat/"):
            with self.subTest(remote=remote):
                self.assertEqual(web_url(remote), FORGE)

    def test_unrecognized_remotes(self):
        for remote in ("/srv/git/labrat.git", "", "https://forge.example"):
            with self.subTest(remote=remote):
                self.assertIsNone(web_url(remote))


class DescribeTests(unittest.TestCase):
    """``git describe`` output becomes a PEP 440 version and a commit link."""

    def test_development_build(self):
        found = describe("0.5.5", "v0.5.4-10-g1a2b3c4d", commit=SHA, repository_url=FORGE,
                         subject="Merge pull request 'Thing' (#86) from fix/thing into main")
        self.assertEqual(found, Build("0.5.5.dev10+g1a2b3c4d", "0.5.5", SHA, 86, f"{FORGE}/commit/{SHA}"))

    def test_release_build_is_the_plain_version(self):
        found = describe("0.5.5", "v0.5.5-0-g1a2b3c4d", subject="Release 0.5.5")
        self.assertEqual((found.version, found.pull, found.commit_url), ("0.5.5", None, None))

    def test_dirty_and_untagged_builds(self):
        self.assertEqual(describe("0.5.5", "v0.5.5-0-g1a2b3c4d", dirty=True).version, "0.5.5.dev0+g1a2b3c4d.dirty")
        self.assertEqual(describe("0.5.5", "1a2b3c4d").version, "0.5.5+g1a2b3c4d")

    def test_unusable_describe_is_the_plain_release(self):
        self.assertEqual(describe("0.5.5", "fatal: not a git repository"), Build("0.5.5", "0.5.5"))


class SourceTests(unittest.TestCase):
    """An image's build file wins over git; with neither, the plain release."""

    def test_build_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "_build.json")
            path.write_text(json.dumps({"describe": "v0.5.4-3-g1a2b3c4d", "commit": SHA,
                                        "subject": "Fix (#12)", "repository_url": FORGE}))
            found = from_file("0.5.5", path)
            self.assertEqual((found.version, found.pull, found.commit_url),
                             ("0.5.5.dev3+g1a2b3c4d", 12, f"{FORGE}/commit/{SHA}"))
            path.write_text("not json")
            self.assertIsNone(from_file("0.5.5", path))
            self.assertIsNone(from_file("0.5.5", Path(folder, "missing.json")))

    def test_order(self):
        recorded = Build("0.5.5.dev1+gaaaaaaaa", "0.5.5")
        live = Build("0.5.5.dev2+gbbbbbbbb", "0.5.5")
        with patch.object(build, "from_file", return_value=recorded), patch.object(build, "from_git", return_value=live):
            self.assertIs(build.current("0.5.5"), recorded)
        with patch.object(build, "from_file", return_value=None), patch.object(build, "from_git", return_value=live):
            self.assertIs(build.current("0.5.5"), live)
        with patch.object(build, "from_file", return_value=None), patch.object(build, "from_git", return_value=None):
            self.assertEqual(build.current("0.5.5"), Build("0.5.5", "0.5.5"))

    def test_git_failure_is_no_build(self):
        with patch.object(build, "_git", side_effect=subprocess.CalledProcessError(128, "git")):
            self.assertIsNone(build.from_git("0.5.5"))


class FooterTests(unittest.TestCase):
    """The footer links the version to its commit and names the pull request."""

    def footer(self, running):
        """Render the landing page as a given build and return its footer.

        Args:
            running: The build the app should report.

        Returns:
            str: The markup from the site footer onwards.
        """
        with patch("labrat.app.app_build", return_value=running):
            fixture.Step4CTests.setUp(self)
        return self.client.get("/").get_data(as_text=True).split('<footer class="site-footer">')[1]

    def test_linked_development_build(self):
        footer = self.footer(Build("0.5.5.dev10+g1a2b3c4d", "0.5.5", SHA, 86, f"{FORGE}/commit/{SHA}"))
        self.assertIn(f'LabRat <a href="{FORGE}/commit/{SHA}" title="Commit {SHA}" rel="noopener">'
                      '0.5.5.dev10+g1a2b3c4d</a> · #86</span>', footer)

    def test_plain_release(self):
        self.assertIn('<span class="readout">LabRat 0.5.5</span>', self.footer(Build("0.5.5", "0.5.5")))


if __name__ == "__main__":
    unittest.main()
