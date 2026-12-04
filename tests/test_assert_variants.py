#!/usr/bin/env python3
"""Tests for the publish-time tree assertion (D43/A1).

The publish job assembles one tree out of every variant job's tree. This is the check
that turns "the matrix probably built everything" into "this tarball contains every
declared ABI" - and the failure it catches (an empty glob) is green everywhere else.
"""

from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import assert_variants as av  # noqa: E402

ONE_ABI = """\
upstream:
  repo: https://github.com/example/demo
  ref: v1.0.0
artifacts:
  path: prebuilds/linux-riscv64/*.node
npm_publish:
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    generate_manifest: true
"""

TWO_ABI = """\
upstream:
  repo: https://github.com/example/demo
  ref: v1.0.0
variants: [glibc, musl]
artifacts:
  glibc: prebuilds/linux-riscv64/*.glibc.node
  musl: prebuilds/linux-riscv64/*.musl.node
npm_publish:
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    generate_manifest: true
"""


class TreeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.packages = self.root / "packages"
        self.tree = self.root / "src"

    def tearDown(self):
        self.tmp.cleanup()

    def recipe(self, stat: str = ONE_ABI, pkg: str = "demo", ver: str = "1.0.0") -> None:
        directory = self.packages.joinpath(*pkg.split("/"), ver)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ".stat").write_text(textwrap.dedent(stat), encoding="utf-8")

    def artifact(self, relative: str) -> None:
        path = self.tree / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("binary", encoding="utf-8")

    def check(self, variants: list[str], pkg: str = "demo", ver: str = "1.0.0") -> list[str]:
        return av.check(self.packages, pkg, ver, self.tree, variants)


class SingleVariantTests(TreeFixture):
    def test_the_artifact_being_present_is_enough(self):
        self.recipe()
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        self.assertEqual(self.check(["glibc"]), [])

    def test_an_empty_glob_is_a_failure(self):
        self.recipe()
        problems = self.check(["glibc"])
        self.assertTrue(any("shipped nothing" in problem for problem in problems), problems)

    def test_a_directory_matching_the_glob_does_not_count(self):
        # A glob that only matches a directory would upload nothing, so it cannot
        # satisfy "one artifact is present".
        self.recipe()
        (self.tree / "prebuilds" / "linux-riscv64").mkdir(parents=True)
        self.assertTrue(any("shipped nothing" in p for p in self.check(["glibc"])))

    def test_a_missing_recipe_is_reported(self):
        problems = self.check(["glibc"], pkg="absent")
        self.assertTrue(any("not found" in problem for problem in problems), problems)


class TwoVariantTests(TreeFixture):
    def test_both_artifacts_together_are_publishable(self):
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        self.artifact("prebuilds/linux-riscv64/demo.musl.node")
        self.assertEqual(self.check(["glibc", "musl"]), [])

    def test_a_missing_variant_tree_is_named(self):
        # The dangerous case: the musl job failed, the glibc job finished, and the
        # package would be published claiming both.
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        problems = self.check(["glibc"])
        self.assertTrue(any("no build tree for it arrived" in problem for problem in problems), problems)
        self.assertTrue(any("musl" in problem for problem in problems), problems)

    def test_a_variant_built_but_not_declared_is_reported(self):
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        problems = self.check(["glibc", "uclibc"])
        self.assertTrue(any("does not declare" in problem for problem in problems), problems)

    def test_a_declared_variant_without_a_file_is_a_failure(self):
        # The job claimed musl and arrived, but its glob matched nothing.
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node.bak")
        problems = self.check(["glibc", "musl"])
        self.assertTrue(any("musl" in problem and "shipped nothing" in problem for problem in problems), problems)


class CommandLineTests(TreeFixture):
    def run_main(self, *args: str) -> int:
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return av.main(["--root", str(self.root), "--tree", str(self.tree), *args])

    def test_a_good_tree_exits_zero(self):
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        self.artifact("prebuilds/linux-riscv64/demo.musl.node")
        self.assertEqual(
            self.run_main("--pkg", "demo", "--ver", "1.0.0", "--variants", "glibc", "musl"), 0
        )

    def test_a_missing_tree_exits_two(self):
        self.recipe()
        self.assertEqual(
            self.run_main("--pkg", "demo", "--ver", "1.0.0", "--variants", "glibc"), 2
        )

    def test_an_incomplete_tree_exits_one(self):
        self.recipe(TWO_ABI)
        self.artifact("prebuilds/linux-riscv64/demo.glibc.node")
        self.assertEqual(
            self.run_main("--pkg", "demo", "--ver", "1.0.0", "--variants", "glibc"), 1
        )


if __name__ == "__main__":
    unittest.main()
