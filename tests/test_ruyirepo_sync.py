#!/usr/bin/env python3
"""Tests for the npm support list that the homepage and ruyirepo publish.

The list is a published claim about what this repository supports, made in two
repositories that are not this one, so the parts that can be decided offline are
decided here:

* which recipes count as riscv64 builds and which are pure JavaScript, and how the
  ABI (``riscv64_glibc`` / ``riscv64_musl``) is decided;
* what ``base`` and ``patch`` are, including the wrapper rule for split packages and
  the ``-`` sentinel a recipe without an upstream increment gets;
* the three outcomes of the registry check (served / not served / lookup failed),
  which are deliberately not the same thing;
* that the two files are byte-stable for a fixed timestamp, and that "only the
  timestamp moved" is distinguishable from "the package list moved".
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import recipe_lib as rl  # noqa: E402
import ruyirepo_sync as sync  # noqa: E402

GOLDEN = ROOT / "tests/golden/ruyirepo"
#: A fixed instant for the snapshots: 2026-11-30 03:00 UTC = 11:00 in UTC+8.
FIXED_STAMP = 1796007600
FIXED_COMMIT = "a1b2c3d"


class FixedLookup:
    """Registry stub: every named package serves the versions it is given."""

    def __init__(self, published: dict[str, list[str]] | None = None, fail: list[str] | None = None):
        self.published = published or {}
        self.fail = fail or []

    def versions(self, package: str) -> list[str] | None:
        if package in self.fail:
            return None
        return self.published.get(package, [])


class FailingRun:
    """Stand-in for ``subprocess.run`` that answers the way ``npm view`` would."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, argv, capture_output=True, text=True, timeout=None):  # noqa: ARG002
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


def clone_recipe(dest_root: Path, pkg: str, ver: str, source: str = "bufferutil/4.2.0") -> Path:
    """Copy a real recipe under ``dest_root`` as ``pkg@ver`` and return its directory.

    Synthetic recipes are built by mutating a recipe that already validates, so a
    fixture failure is about the field under test and not about a hand-written
    ``.stat`` that would not pass ``validate_stat`` in the first place. The copy is
    renamed to the fixture's own name and version, so a registry stub keyed by that
    name actually applies to it.
    """
    src = ROOT / "packages" / source
    parts = pkg.split("/")
    dest = dest_root / "packages"
    for part in parts:
        dest = dest / part
    dest = dest / ver
    shutil.copytree(src, dest)

    def rename(stat: dict) -> None:
        for entry in stat.get("npm_publish") or []:
            entry["name"] = pkg
            entry["version"] = ver
            if pkg.startswith("@"):
                # validate_stat pins a declared base to "<name>-<version>.tgz", which for
                # a scope is not npm's file name; such fixtures exercise the *derived*
                # base instead, which is what a scoped wrapper actually gets.
                entry.pop("base", None)
                entry.pop("overlay", None)
                entry["kind"] = "source-tree"
            elif isinstance(entry.get("base"), dict):
                entry["base"]["url"] = f"https://registry.npmjs.org/{pkg}/-/{pkg}-{ver}.tgz"
        if pkg.startswith("@"):
            # A scoped fixture is a wrapper, not this project's two-ABI prebuild recipe:
            # one glob, and no ABI declaration to contradict it.
            stat["artifacts"] = {"path": "prebuilds/linux-riscv64/*.node"}
            stat.pop("variants", None)

    edit_stat(dest, rename)
    return dest


def edit_stat(recipe_dir: Path, mutate) -> None:
    """Apply ``mutate`` to the recipe's ``.stat`` mapping and write it back."""
    import yaml

    path = recipe_dir / ".stat"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def main_entry(stat: dict) -> dict:
    for entry in stat["npm_publish"]:
        if entry.get("role") == "main":
            return entry
    raise AssertionError("fixture has no main publish entry")


# --------------------------------------------------------------------------
# arch detection
# --------------------------------------------------------------------------


class ArchDetectionTests(unittest.TestCase):
    """``arch`` is a list now: one version can ship more than one ABI (D43/A17)."""

    def test_covers_answers_where_the_package_runs(self):
        # codex: one static musl build, but the homepage should still say glibc works,
        # because that is what a consumer asks the field (CX9/Q10).
        stat = {"variants": ["musl"], "covers": ["glibc", "musl"]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_covers_is_absent_for_every_recipe_that_does_not_declare_it(self):
        # The daily data comparison would open a pull request for any difference, so a
        # recipe without the field must keep producing exactly what variants produced.
        stat = {"variants": ["glibc", "musl"]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_a_platform_target_decides_the_abi(self):
        stat = {
            "npm_publish": [
                {"role": "binding", "name": "@x/binding-linux-riscv64-gnu", "cpu": "riscv64", "os": "linux", "libc": "glibc"},
            ]
        }
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc"])

    def test_a_platform_target_without_libc_defaults_to_glibc(self):
        stat = {"npm_publish": [{"role": "binding", "name": "@x/b", "cpu": "riscv64", "os": "linux"}]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc"])

    def test_musl_is_read_from_the_libc_field(self):
        stat = {
            "npm_publish": [
                {"role": "binding", "name": "@x/b-musl", "cpu": "riscv64", "os": "linux", "libc": "musl"},
            ]
        }
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_musl"])

    def test_two_platform_targets_are_two_abis(self):
        # rolldown after musl support: one wrapper, two platform packages.
        stat = {
            "npm_publish": [
                {"role": "binding", "name": "@x/b-gnu", "cpu": "riscv64", "os": "linux", "libc": "glibc"},
                {"role": "binding", "name": "@x/b-musl", "cpu": "riscv64", "os": "linux", "libc": "musl"},
            ]
        }
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_an_optional_dependency_on_a_platform_package_counts(self):
        # A wrapper whose own publish target mentions no cpu: the riscv64 support is
        # the platform package it depends on.
        stat = {
            "npm_publish": [
                {
                    "role": "main",
                    "name": "wrapper",
                    "optional_dependencies": ["@wrapper/binding-linux-riscv64-musl"],
                }
            ]
        }
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_musl"])

    def test_both_optional_dependencies_are_both_abis(self):
        stat = {
            "npm_publish": [
                {
                    "role": "main",
                    "name": "wrapper",
                    "optional_dependencies": [
                        "@wrapper/binding-linux-riscv64-gnu",
                        "@wrapper/binding-linux-riscv64-musl",
                    ],
                }
            ]
        }
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_an_overlay_path_counts(self):
        stat = {"npm_publish": [{"role": "main", "name": "p", "overlay": ["prebuilds/linux-riscv64"]}]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc"])

    def test_a_file_name_tag_carries_the_abi(self):
        # node-gyp-build reads libc from "pkg.glibc.node" / "pkg.musl.node", never from a
        # directory suffix (measured 2026-11-25 in the change-log): a directory name with
        # "-musl" in it is not how that loader looks.
        stat = {"artifacts": {"path": "prebuilds/linux-riscv64/*.musl.node"}}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_musl"])

    def test_two_file_name_tags_are_two_abis(self):
        stat = {"artifacts": {"path": "prebuilds/linux-riscv64/*.node"},
                "npm_publish": [{"role": "main", "name": "p", "overlay": ["prebuilds/linux-riscv64/p.musl.node"]}]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_musl"])

    def test_the_variants_field_is_the_primary_source(self):
        stat = {"variants": ["glibc", "musl"]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_a_single_variant_is_still_a_list(self):
        # One shape for the column, so adding musl later does not rewrite the format.
        stat = {"variants": ["glibc"]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc"])

    def test_the_order_is_fixed_regardless_of_the_declaration(self):
        stat = {"variants": ["musl", "glibc"]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc", "riscv64_musl"])

    def test_an_unknown_variant_is_reported_not_dropped(self):
        # Dropping it would publish a row claiming less support than the recipe asks for.
        self.assertEqual(sync.riscv64_arches({"variants": ["uclibc"]}), ["riscv64_uclibc"])

    def test_artifacts_path_counts_when_nothing_else_says_riscv64(self):
        stat = {"artifacts": {"path": "prebuilds/linux-riscv64/*.node"}, "npm_publish": [{"role": "main", "name": "p"}]}
        self.assertEqual(sync.riscv64_arches(stat), ["riscv64_glibc"])

    def test_pure_javascript_only_package_is_noarch(self):
        # No cpu, no overlay, no riscv64 anywhere: the package needs no build of its own.
        stat = {"artifacts": {"path": "dist/*.js"}, "npm_publish": [{"role": "main", "name": "p", "dir": "dist"}]}
        self.assertIsNone(sync.riscv64_arches(stat))


# --------------------------------------------------------------------------
# base and patch
# --------------------------------------------------------------------------


class LinkTests(unittest.TestCase):
    def test_a_declared_base_is_used_as_is(self):
        stat = {
            "npm_publish": [
                {
                    "role": "main",
                    "name": "pkg",
                    "base": {"kind": "upstream-tarball", "url": "https://registry.npmjs.org/pkg/-/pkg-1.0.0.tgz"},
                }
            ]
        }
        url, derived = sync.base_of(stat, "pkg", "1.0.0")
        self.assertEqual(url, "https://registry.npmjs.org/pkg/-/pkg-1.0.0.tgz")
        self.assertFalse(derived)

    def test_an_undeclared_base_falls_back_to_npms_convention(self):
        # rolldown's wrapper publishes upstream's manifest but declares no base.
        stat = {"npm_publish": [{"role": "main", "name": "wrapper", "manifest_shape": "upstream"}]}
        url, derived = sync.base_of(stat, "wrapper", "1.2.3")
        self.assertEqual(url, "https://registry.npmjs.org/wrapper/-/wrapper-1.2.3.tgz")
        self.assertTrue(derived)

    def test_a_scoped_name_drops_its_scope_from_the_file_name(self):
        self.assertEqual(
            sync.tarball_url("@scope/pkg", "1.0.0"),
            "https://registry.npmjs.org/@scope/pkg/-/pkg-1.0.0.tgz",
        )

    def test_patches_are_raw_links_on_the_source_branch(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "demo", "1.0.0")
            target = rl.Target(pkg="demo", ver="1.0.0", path=recipe)
            stat = rl.load_stat(target)
            urls = sync.patch_urls(target, stat, "RuyiRepo/npm-riscv64", "main")
            self.assertEqual(len(urls), 1)
            self.assertEqual(
                urls[0],
                "https://raw.githubusercontent.com/RuyiRepo/npm-riscv64/main/"
                "packages/demo/1.0.0/upstream/riscv64-prebuild.patch",
            )

    def test_several_increments_are_sorted_and_comma_joined(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "demo", "1.0.0")
            (recipe / "upstream" / "another.patch").write_text("--- a\n+++ b\n", encoding="utf-8")

            def mutate(stat: dict) -> None:
                stat["upstream_increments"].append(
                    {"patch": "upstream/another.patch", "touches": ["x"], "pr": "another increment"}
                )

            edit_stat(recipe, mutate)
            target = rl.Target(pkg="demo", ver="1.0.0", path=recipe)
            urls = sync.patch_urls(target, rl.load_stat(target), "RuyiRepo/npm-riscv64", "main")
            self.assertEqual([u.rsplit("/", 1)[-1] for u in urls], ["another.patch", "riscv64-prebuild.patch"])

    def test_a_recipe_without_increments_gets_the_dash(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "demo", "1.0.0")
            edit_stat(recipe, lambda stat: stat.pop("upstream_increments"))
            result = sync.collect(root / "packages", "RuyiRepo/npm-riscv64", "main", FixedLookup({"demo": ["1.0.0"]}))
            self.assertEqual([e["patch"] for e in result.riscv64], [sync.EMPTY_PATCH])


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------


class CollectTests(unittest.TestCase):
    def collect_in(self, root: Path, published: dict[str, list[str]] | None = None, fail=None) -> sync.Sync:
        return sync.collect(
            root / "packages",
            "RuyiRepo/npm-riscv64",
            "main",
            FixedLookup(published, fail),
        )

    def test_a_scoped_package_keeps_its_scope_in_the_name_and_the_patch_path(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "@scope/demo", "1.0.0")

            result = self.collect_in(root, {"@scope/demo": ["1.0.0"]})
            self.assertEqual(len(result.riscv64), 1)
            entry = result.riscv64[0]
            self.assertEqual(entry["name"], "@scope/demo")
            self.assertEqual(entry["base"], "https://registry.npmjs.org/@scope/demo/-/demo-1.0.0.tgz")
            self.assertIn("packages/@scope/demo/1.0.0/upstream/", entry["patch"])

    def test_a_pure_javascript_recipe_lands_in_noarch(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "js-only", "1.0.0")

            def mutate(stat: dict) -> None:
                entry = main_entry(stat)
                entry.pop("base", None)
                entry["kind"] = "source-tree"
                entry.pop("overlay", None)
                # The clone is a real recipe, so it may declare per-ABI globs; a
                # pure-JavaScript recipe declares no ABI at all and has one glob.
                stat["artifacts"] = {"path": "dist/*.js"}
                stat.pop("variants", None)
                stat.pop("upstream_increments")

            edit_stat(recipe, mutate)
            result = self.collect_in(root, {"js-only": ["1.0.0"]})
            self.assertEqual(result.riscv64, [])
            self.assertEqual(result.noarch, [{"name": "js-only", "version": "1.0.0"}])

    def test_a_disabled_recipe_is_reported_not_listed(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "demo", "1.0.0")
            (recipe / rl.DISABLE_FILE).write_text("reason: waiting for upstream\n", encoding="utf-8")
            result = self.collect_in(root, {"demo": ["1.0.0"]})
            self.assertEqual(result.riscv64, [])
            self.assertEqual(result.disabled, ["demo@1.0.0"])

    def test_a_malformed_recipe_is_left_out_with_a_reason(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            recipe = clone_recipe(root, "broken", "1.0.0")
            edit_stat(recipe, lambda stat: stat.pop("artifacts"))
            result = self.collect_in(root, {"broken": ["1.0.0"]})
            self.assertEqual(result.riscv64, [])
            self.assertEqual(len(result.skipped), 1)
            self.assertIn("artifacts.path", result.skipped[0]["reason"])

    def test_registry_says_the_version_is_missing_so_the_row_is_dropped(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            clone_recipe(root, "demo", "1.0.0")
            result = self.collect_in(root, {"demo": ["0.9.0"]})
            self.assertEqual(result.riscv64, [])
            self.assertEqual(result.not_published, [{"name": "demo", "version": "1.0.0"}])

    def test_registry_lookup_failure_keeps_the_row_and_marks_it(self):
        # A flaky registry must not delete rows: the entry is kept and named instead.
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            clone_recipe(root, "demo", "1.0.0")
            result = self.collect_in(root, {}, fail=["demo"])
            self.assertEqual(len(result.riscv64), 1)
            self.assertEqual(result.not_published, [])
            self.assertEqual(result.unchecked, ["demo"])

    def test_rows_are_sorted_by_name_then_version(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for pkg, ver in (("zulu", "1.0.0"), ("alpha", "2.0.0"), ("alpha", "1.10.0"), ("alpha", "1.9.0")):
                clone_recipe(root, pkg, ver)
            result = self.collect_in(root, {"alpha": ["1.9.0", "1.10.0", "2.0.0"], "zulu": ["1.0.0"]})
            pairs = [(e["name"], e["version"]) for e in result.riscv64]
            self.assertEqual(pairs, [("alpha", "1.9.0"), ("alpha", "1.10.0"), ("alpha", "2.0.0"), ("zulu", "1.0.0")])


# --------------------------------------------------------------------------
# the registry client
# --------------------------------------------------------------------------


class RegistryLookupTests(unittest.TestCase):
    def test_a_list_of_versions_is_read(self):
        lookup = sync.RegistryLookup(run=FailingRun(0, stdout='["1.0.0","1.1.0"]'))
        self.assertEqual(lookup.versions("pkg"), ["1.0.0", "1.1.0"])

    def test_a_single_version_comes_back_as_a_bare_string(self):
        lookup = sync.RegistryLookup(run=FailingRun(0, stdout='"1.0.0"'))
        self.assertEqual(lookup.versions("pkg"), ["1.0.0"])

    def test_empty_output_means_the_registry_knows_nothing(self):
        lookup = sync.RegistryLookup(run=FailingRun(0, stdout=""))
        self.assertEqual(lookup.versions("pkg"), [])

    def test_a_404_means_answered_and_nothing_there(self):
        lookup = sync.RegistryLookup(run=FailingRun(1, stderr="npm error code E404"))
        self.assertEqual(lookup.versions("pkg"), [])

    def test_any_other_failure_returns_none(self):
        lookup = sync.RegistryLookup(run=FailingRun(1, stderr="npm error code ECONNREFUSED"))
        self.assertIsNone(lookup.versions("pkg"))

    def test_a_missing_npm_binary_returns_none(self):
        def explode(*args, **kwargs):  # noqa: ARG001
            raise OSError("npm not found")

        lookup = sync.RegistryLookup(run=explode)
        self.assertIsNone(lookup.versions("pkg"))

    def test_unparseable_output_returns_none(self):
        lookup = sync.RegistryLookup(run=FailingRun(0, stdout="not json"))
        self.assertIsNone(lookup.versions("pkg"))

    def test_the_lookup_hands_npm_a_writable_cache(self):
        # A runner whose $HOME is read-only would otherwise degrade every lookup to
        # "unchecked", quietly losing the verification.
        seen: list[list[str]] = []

        def counted(argv, **kwargs):  # noqa: ARG001
            seen.append(list(argv))
            return FailingRun(0, stdout='["1.0.0"]')(argv)

        sync.RegistryLookup(run=counted, cache_dir="/tmp/explicit-cache").versions("pkg")
        self.assertIn("--cache", seen[0])
        self.assertEqual(seen[0][seen[0].index("--cache") + 1], "/tmp/explicit-cache")

    def test_the_lookup_is_cached_per_package(self):
        calls: list[list[str]] = []

        def counted(argv, **kwargs):  # noqa: ARG001
            calls.append(argv)
            return FailingRun(0, stdout='["1.0.0"]')(argv)

        lookup = sync.RegistryLookup(run=counted)
        lookup.versions("pkg")
        lookup.versions("pkg")
        self.assertEqual(len(calls), 1)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


class RenderTests(unittest.TestCase):
    def sample(self) -> sync.Sync:
        return sync.Sync(
            riscv64=[
                {"name": "a", "version": "1.0.0", "arch": ["riscv64_glibc"], "base": "https://registry.npmjs.org/a/-/a-1.0.0.tgz", "patch": "-"},
                {"name": "longer-name", "version": "2.0.0", "arch": ["riscv64_musl"], "base": "https://registry.npmjs.org/longer-name/-/longer-name-2.0.0.tgz", "patch": "https://raw.githubusercontent.com/o/r/main/packages/longer-name/2.0.0/upstream/x.patch"},
            ],
            noarch=[{"name": "js", "version": "3.0.0"}],
        )

    def test_updated_at_is_a_string(self):
        doc = sync.document(self.sample(), FIXED_STAMP)
        self.assertIsInstance(doc["updated_at"], str)
        self.assertEqual(doc["updated_at"], str(FIXED_STAMP))

    def test_both_arch_arrays_always_exist(self):
        doc = sync.document(sync.Sync(), FIXED_STAMP)
        self.assertEqual(sorted(doc["supportedSoftware"]), ["noarch", "riscv64"])
        self.assertEqual(doc["supportedSoftware"]["riscv64"], [])

    def test_json_is_byte_stable(self):
        first = sync.render_json(self.sample(), FIXED_STAMP)
        second = sync.render_json(self.sample(), FIXED_STAMP)
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("}\n"))

    def test_the_footer_shows_the_utc_plus_8_time(self):
        line = sync.footer(FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        self.assertEqual(line, "Last updated: 2026-11-30 11:00 (UTC+8) · source: RuyiRepo/npm-riscv64@main (abc123)")

    def test_the_markdown_table_is_padded_like_pypi_md(self):
        text = sync.render_markdown(self.sample(), FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        lines = text.splitlines()
        header, separator, *_rows = lines
        # pandas to_markdown pads every cell to the widest value and puts ":---..." in
        # the separator, one dash more than the cell is wide (the colon takes a slot).
        widths = [len(cell) for cell in header.split("|")[1:-1]]
        for width, cell in zip(widths, separator.split("|")[1:-1]):
            self.assertEqual(len(cell), width)
            self.assertTrue(cell.startswith(":"))
            self.assertEqual(set(cell[1:]), {"-"})
            self.assertEqual(cell.count("-"), width - 1)
        self.assertEqual(len(lines), 2 + 2 + 2)  # header + separator + 2 rows + blank + footer

    def test_base_and_patch_are_links(self):
        # A17: the reader wants something to click; a raw URL makes every row unscannable.
        text = sync.render_markdown(self.sample(), FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        lines = text.splitlines()
        base_row = [line for line in lines if line.startswith("| a ")][0]
        patch_row = [line for line in lines if line.startswith("| longer-name ")][0]
        self.assertIn("[a-1.0.0.tgz](https://registry.npmjs.org/a/-/a-1.0.0.tgz)", base_row)
        # The label is the file name, so the cell says which artifact it points at.
        self.assertIn(
            "[x.patch](https://raw.githubusercontent.com/o/r/main/packages/longer-name/2.0.0/upstream/x.patch)",
            patch_row,
        )

    def test_a_row_without_an_increment_keeps_the_dash(self):
        text = sync.render_markdown(self.sample(), FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        row = [line for line in text.splitlines() if line.startswith("| a ")][0]
        self.assertIn("| - ", row)
        self.assertNotIn("[](", row)

    def test_several_increments_share_one_cell(self):
        # One row per version (A3), so a second patch joins the cell rather than adding
        # a row (Q14).
        sample = self.sample()
        sample.riscv64[0]["patch"] = (
            "https://raw.githubusercontent.com/o/r/main/packages/a/1.0.0/upstream/x.patch, "
            "https://raw.githubusercontent.com/o/r/main/packages/a/1.0.0/upstream/y.patch"
        )
        text = sync.render_markdown(sample, FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        row = [line for line in text.splitlines() if line.startswith("| a ")][0]
        self.assertIn("[x.patch](https://raw.githubusercontent.com/o/r/main/packages/a/1.0.0/upstream/x.patch), [y.patch]", row)

    def test_a_url_with_parentheses_cannot_break_the_cell(self):
        # A ")" in a URL would end the link target early and turn the rest of the row into
        # a separate column, so the URL part is percent-encoded.
        rendered = sync.link_cell("https://example.com/a(b)/c.tgz")
        self.assertEqual(rendered, "[c.tgz](https://example.com/a%28b%29/c.tgz)")

    def test_arch_is_a_pandas_style_list_in_one_cell(self):
        sample = self.sample()
        sample.riscv64[0]["arch"] = ["riscv64_glibc", "riscv64_musl"]
        text = sync.render_markdown(sample, FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        row = [line for line in text.splitlines() if line.startswith("| a ")][0]
        self.assertIn("['riscv64_glibc', 'riscv64_musl']", row)

    def test_the_markdown_ends_with_a_newline(self):
        text = sync.render_markdown(self.sample(), FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        self.assertTrue(text.endswith("\n"))
        self.assertFalse(text.endswith("\n\n"))

    def test_prereleases_sort_before_their_release(self):
        self.assertLess(sync.version_key("1.2.3-beta.1"), sync.version_key("1.2.3"))
        self.assertLess(sync.version_key("1.2.3"), sync.version_key("1.2.10"))
        self.assertLess(sync.version_key("1.9.0"), sync.version_key("1.10.0"))


# --------------------------------------------------------------------------
# document validation
# --------------------------------------------------------------------------


class PrBodyTests(unittest.TestCase):
    """The PR body, which is the only thing a reviewer reads."""

    PUBLISHED = {"bufferutil": ["4.2.0"], "rolldown": ["1.3.3"], "utf-8-validate": ["6.0.6"]}

    def body(self, change) -> str:
        lookup = FixedLookup(self.PUBLISHED)
        result = sync.collect(ROOT / "packages", "RuyiRepo/npm-riscv64", "main", lookup)
        return sync.render_pr_body(
            result, change, ("RuyiRepo/RuyiRepo.github.io", "src/data/npm.json"),
            "2026-11-30 11:00 (UTC+8)", "RuyiRepo/npm-riscv64", "main", FIXED_COMMIT,
        )

    def test_the_first_run_does_not_print_an_empty_table(self):
        # A header and a separator with no rows is noise; the sentence above already says
        # what happened.
        body = self.body(sync.Change(exists=False))
        self.assertNotIn("| change | packages |", body)
        self.assertIn("this PR creates it", body)

    def test_a_timestamp_only_run_reports_the_count_in_one_row(self):
        body = self.body(sync.Change(exists=True, timestamp_only=True, unchanged=3, previous_updated_at="1796000000"))
        self.assertIn("No package changes", body)
        self.assertIn("previous timestamp: `1796000000`", body)
        self.assertIn("| unchanged | 3 row(s) |", body)
        self.assertNotIn("| added |", body)
        self.assertNotIn("| updated |", body)
        self.assertNotIn("| removed |", body)

    def test_an_empty_list_does_not_print_a_header_only_table(self):
        body = self.body(sync.Change(exists=True, timestamp_only=True, unchanged=0))
        self.assertNotIn("| change | packages |", body)

    def test_a_real_change_prints_the_rows_it_has(self):
        body = self.body(sync.Change(exists=True, added=["demo@1.0.0"], unchanged=2))
        self.assertIn("| change | packages |", body)
        self.assertIn("| added | `demo@1.0.0` |", body)
        self.assertIn("| unchanged | 2 row(s) |", body)
        self.assertNotIn("| updated |", body)


class DocumentTests(unittest.TestCase):
    def good(self) -> dict:
        return sync.document(
            sync.Sync(
                riscv64=[
                    {"name": "demo", "version": "1.0.0", "arch": ["riscv64_glibc"],
                     "base": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz", "patch": "-"}
                ],
                noarch=[{"name": "js", "version": "1.0.0"}],
            ),
            FIXED_STAMP,
        )

    def test_a_good_document_has_no_problems(self):
        self.assertEqual(sync.problems_with_document(self.good()), [])

    def test_an_integer_timestamp_is_rejected(self):
        doc = self.good()
        doc["updated_at"] = FIXED_STAMP
        self.assertTrue(any("numeric string" in p for p in sync.problems_with_document(doc)))

    def test_the_arch_keys_are_fixed(self):
        doc = self.good()
        doc["supportedSoftware"]["any"] = doc["supportedSoftware"].pop("noarch")
        self.assertTrue(any("exactly riscv64 and noarch" in p for p in sync.problems_with_document(doc)))

    def test_an_unknown_abi_is_rejected(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["arch"] = ["riscv64_uclibc"]
        problems = sync.problems_with_document(doc)
        self.assertTrue(any("unknown values" in p for p in problems), problems)

    def test_a_bare_string_arch_is_rejected(self):
        # The old format. Keeping it accepted would let the two shapes drift apart.
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["arch"] = "riscv64_glibc"
        problems = sync.problems_with_document(doc)
        self.assertTrue(any("must be a list" in p for p in problems), problems)

    def test_a_reversed_order_is_rejected(self):
        # Fixed order keeps the daily file stable: a flip would open a PR for nothing.
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["arch"] = ["riscv64_musl", "riscv64_glibc"]
        problems = sync.problems_with_document(doc)
        self.assertTrue(any("fixed order" in p for p in problems), problems)

    def test_a_repeated_abi_is_rejected(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["arch"] = ["riscv64_glibc", "riscv64_glibc"]
        problems = sync.problems_with_document(doc)
        self.assertTrue(any("repeats" in p for p in problems), problems)

    def test_a_base_outside_the_allowed_hosts_is_rejected(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["base"] = "https://example.org/demo-1.0.0.tgz"
        self.assertTrue(any("allowed URL" in p for p in sync.problems_with_document(doc)))

    def test_the_dash_patch_is_allowed(self):
        self.assertEqual(sync.problems_with_document(self.good()), [])

    def test_a_patch_that_is_not_a_url_or_a_dash_is_rejected(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["patch"] = "see the repo"
        self.assertTrue(any("patch is not an allowed URL" in p for p in sync.problems_with_document(doc)))

    def test_duplicate_rows_are_rejected(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"].append(dict(doc["supportedSoftware"]["riscv64"][0]))
        self.assertTrue(any("duplicates" in p for p in sync.problems_with_document(doc)))

    def test_a_scopes_name_must_look_like_scope_slash_name(self):
        doc = self.good()
        doc["supportedSoftware"]["riscv64"][0]["name"] = "@scope"
        self.assertTrue(any("@scope/name" in p for p in sync.problems_with_document(doc)))

    def test_noarch_rows_carry_only_name_and_version(self):
        doc = self.good()
        doc["supportedSoftware"]["noarch"][0]["base"] = "https://registry.npmjs.org/js/-/js-1.0.0.tgz"
        self.assertTrue(any("unexpected keys" in p for p in sync.problems_with_document(doc)))


# --------------------------------------------------------------------------
# comparing with what the target repository already holds
# --------------------------------------------------------------------------


class CompareTests(unittest.TestCase):
    def new_doc(self) -> dict:
        return sync.document(
            sync.Sync(
                riscv64=[
                    {"name": "demo", "version": "1.0.0", "arch": ["riscv64_glibc"],
                     "base": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz", "patch": "-"}
                ]
            ),
            FIXED_STAMP,
        )

    def test_a_missing_file_is_reported_as_absent(self):
        change = sync.compare_json(json.dumps(self.new_doc()), None)
        self.assertFalse(change.exists)
        self.assertFalse(change.package_changed)

    def test_only_the_timestamp_moving_is_reported_as_such(self):
        old = self.new_doc()
        old["updated_at"] = "1796000000"
        change = sync.compare_json(json.dumps(self.new_doc()), json.dumps(old))
        self.assertTrue(change.exists)
        self.assertTrue(change.timestamp_only)
        self.assertEqual(change.previous_updated_at, "1796000000")
        self.assertEqual(change.unchanged, 1)

    def test_a_new_row_is_a_package_change(self):
        old = self.new_doc()
        old["supportedSoftware"]["riscv64"] = []
        change = sync.compare_json(json.dumps(self.new_doc()), json.dumps(old))
        self.assertFalse(change.timestamp_only)
        self.assertEqual(change.added, ["demo@1.0.0"])

    def test_a_removed_row_is_a_package_change(self):
        old = self.new_doc()
        old["supportedSoftware"]["riscv64"].append(
            {"name": "gone", "version": "2.0.0", "arch": ["riscv64_glibc"],
             "base": "https://registry.npmjs.org/gone/-/gone-2.0.0.tgz", "patch": "-"}
        )
        change = sync.compare_json(json.dumps(self.new_doc()), json.dumps(old))
        self.assertEqual(change.removed, ["gone@2.0.0"])

    def test_a_changed_link_is_an_update_not_an_add(self):
        old = self.new_doc()
        old["supportedSoftware"]["riscv64"][0]["patch"] = "https://raw.githubusercontent.com/o/r/main/x.patch"
        change = sync.compare_json(json.dumps(self.new_doc()), json.dumps(old))
        self.assertEqual(change.updated, ["demo@1.0.0"])

    def test_markdown_comparison_ignores_the_footer_line(self):
        sample = sync.Sync(
            riscv64=[
                {"name": "demo", "version": "1.0.0", "arch": ["riscv64_glibc"],
                 "base": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz", "patch": "-"}
            ]
        )
        new = sync.render_markdown(sample, FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", "abc123")
        old = sync.render_markdown(sample, FIXED_STAMP - 86400, "RuyiRepo/npm-riscv64", "main", "def456")
        change = sync.compare_markdown(new, old)
        self.assertTrue(change.timestamp_only)
        self.assertEqual(change.unchanged, 1)

    def test_markdown_comparison_sees_a_new_row(self):
        new = "| name | version | arch | base | patch |\n|:---|:---|:---|:---|:---|\n"
        old = new + "| demo | 1.0.0 | riscv64_glibc | b | - |\n"
        change = sync.compare_markdown(new, old)
        self.assertEqual(change.removed, ["demo@1.0.0"])

    def test_unparseable_target_json_counts_as_absent(self):
        change = sync.compare_json(json.dumps(self.new_doc()), "{not json")
        self.assertFalse(change.exists)


# --------------------------------------------------------------------------
# the two snapshots
# --------------------------------------------------------------------------


class GoldenTests(unittest.TestCase):
    def test_the_real_recipes_match_their_snapshot(self):
        lookup = FixedLookup(
            {
                # Same fixture as tests/regen_ruyirepo_golden.py: the snapshot covers the
                # row codex will publish, so a change to the single-build/two-libc row
                # shows up in review before it ships.
                "@openai/codex": ["0.174.0"],
                "bufferutil": ["4.2.0"],
                "rolldown": ["1.3.3"],
                "utf-8-validate": ["6.0.6"],
            }
        )
        result = sync.collect(ROOT / "packages", "RuyiRepo/npm-riscv64", "main", lookup)
        json_text = sync.render_json(result, FIXED_STAMP)
        md_text = sync.render_markdown(result, FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", FIXED_COMMIT)
        expected_json = (GOLDEN / "npm.json").read_text(encoding="utf-8")
        expected_md = (GOLDEN / "npm.md").read_text(encoding="utf-8")
        self.assertEqual(
            json_text, expected_json,
            "npm.json drifted from the snapshot; regenerate deliberately (tests/regen_ruyirepo_golden.py)",
        )
        self.assertEqual(
            md_text, expected_md,
            "npm.md drifted from the snapshot; regenerate deliberately (tests/regen_ruyirepo_golden.py)",
        )

    def test_the_snapshot_lists_the_real_packages(self):
        doc = json.loads((GOLDEN / "npm.json").read_text(encoding="utf-8"))
        names = [row["name"] for row in doc["supportedSoftware"]["riscv64"]]
        self.assertEqual(names, ["@openai/codex", "bufferutil", "rolldown", "utf-8-validate"])
        for row in doc["supportedSoftware"]["riscv64"]:
            # An array even for one ABI: a row is "the ABIs this version covers", and a
            # consumer reading it must not have to branch on string vs list (A17).
            self.assertIsInstance(row["arch"], list)
            self.assertEqual(row["arch"][0], "riscv64_glibc")
            self.assertTrue(row["base"].startswith("https://registry.npmjs.org/"))
            # A recipe without an upstream increment has nothing to link, and says so with
            # a dash rather than an empty cell a reader would mistake for a missing value.
            self.assertTrue(
                row["patch"] == "-" or row["patch"].startswith("https://raw.githubusercontent.com/"),
                row["patch"],
            )


# --------------------------------------------------------------------------
# the command line
# --------------------------------------------------------------------------


class WorkflowTests(unittest.TestCase):
    """The workflow's shape, checked here because Actions cannot be run offline."""

    WORKFLOW = ROOT / ".github/workflows/sync-ruyirepo.yml"
    PR_SCRIPT = ROOT / "scripts/ruyirepo_pr.sh"

    def workflow(self) -> dict:
        import yaml

        return yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))

    def triggers(self, workflow: dict) -> dict:
        return workflow.get("on") or workflow.get(True) or {}

    def steps_of(self, job: dict) -> list[dict]:
        return [step for step in job.get("steps", []) if isinstance(step, dict)]

    def test_it_runs_once_a_day_at_11_utc_plus_8(self):
        triggers = self.triggers(self.workflow())
        self.assertEqual([c["cron"] for c in triggers["schedule"]], ["0 3 * * *"])

    def test_it_also_runs_on_a_dispatch_and_on_a_push_to_main(self):
        triggers = self.triggers(self.workflow())
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertIn("packages/**", triggers["push"]["paths"])

    def test_the_uploaded_paths_are_not_hidden(self):
        # actions/upload-artifact skips hidden paths, and a leading dot is how the
        # physical layer lost its handoff once.
        text = self.WORKFLOW.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("path:"):
                value = stripped.split(":", 1)[1].strip()
                self.assertFalse(value.startswith("."), f"hidden artifact path: {value}")

    def test_the_artifact_names_are_literal_and_slash_free(self):
        # A name with "/" is rejected by upload-artifact, and an expression there fails
        # silently on a recipe whose name happens to contain a slash.
        names = []
        for job in self.workflow()["jobs"].values():
            for step in self.steps_of(job):
                if "upload-artifact" in str(step.get("uses", "")):
                    names.append(str(step.get("with", {}).get("name", "")))
        self.assertTrue(names, "no artifact upload found")
        for name in names:
            self.assertNotIn("/", name)
            self.assertNotIn("${{", name)

    def test_every_checkout_keeps_credentials_out_of_the_repository(self):
        for job_name, job in self.workflow()["jobs"].items():
            for step in self.steps_of(job):
                if str(step.get("uses", "")).startswith("actions/checkout"):
                    self.assertFalse(
                        step.get("with", {}).get("persist-credentials", True),
                        f"{job_name}: checkout must not persist credentials",
                    )

    def test_every_job_that_runs_a_repository_script_checks_it_out(self):
        # A job that only downloads an artifact has no working tree: calling
        # scripts/ruyirepo_pr.sh there dies with 127 ("No such file or directory").
        text = self.WORKFLOW.read_text(encoding="utf-8")
        for job_name, job in self.workflow()["jobs"].items():
            uses_repo_script = any(
                "scripts/" in str(step.get("run", "")) for step in self.steps_of(job)
            )
            if not uses_repo_script:
                continue
            checkouts = [
                step for step in self.steps_of(job)
                if str(step.get("uses", "")).startswith("actions/checkout")
            ]
            self.assertTrue(checkouts, f"{job_name} runs a repository script but never checks the repository out")

    def test_every_script_a_job_runs_exists_in_this_repository(self):
        # A renamed or mistyped path fails only inside the runner, with exit code 127.
        import re

        referenced = set()
        for job in self.workflow()["jobs"].values():
            for step in self.steps_of(job):
                for match in re.finditer(r"scripts/([a-z0-9_]+\.[a-z]+)", str(step.get("run", ""))):
                    referenced.add(f"scripts/{match.group(1)}")
        self.assertTrue(referenced, "no script references found")
        for path in sorted(referenced):
            self.assertTrue((ROOT / path).is_file(), f"the workflow runs {path}, which does not exist")

    def test_the_pr_jobs_use_the_bot_token_and_the_pr_script(self):
        jobs = self.workflow()["jobs"]
        pr = jobs["pr"]
        joined = "\n".join(str(step.get("run", "")) for step in self.steps_of(pr))
        self.assertIn("scripts/ruyirepo_pr.sh", joined)
        token = "\n".join(str(step.get("env", {})) for step in self.steps_of(pr))
        self.assertIn("secrets.RUYI_SYNC_TOKEN", token)
        for name in ("RUYI_SYNC_BOT_NAME", "RUYI_SYNC_BOT_EMAIL", "RUYI_SYNC_ASSIGNEE", "RUYI_SYNC_REVIEWERS"):
            self.assertIn(name, token)

    def test_the_checks_job_never_pushes_and_never_opens_a_pr(self):
        jobs = self.workflow()["jobs"]
        check = jobs["check"]
        joined = "\n".join(str(step.get("run", "")) for step in self.steps_of(check))
        self.assertNotIn("gh pr create", joined)
        self.assertNotIn("git push", joined)
        self.assertIn("scripts/ruyirepo_sync.py", joined)

    def test_the_checks_job_writes_to_the_run_summary(self):
        jobs = self.workflow()["jobs"]
        joined = "\n".join(str(step.get("run", "")) for step in self.steps_of(jobs["check"]))
        self.assertIn("GITHUB_STEP_SUMMARY", joined)
        self.assertIn("::warning::", joined)

    def test_the_branch_name_carries_update_npm_and_a_utc_datetime(self):
        jobs = self.workflow()["jobs"]
        joined = "\n".join(str(step.get("run", "")) for step in self.steps_of(jobs["pr"]))
        self.assertIn('branch="update-npm-$(date -u +%Y-%m-%dT%H-%M-%SZ)"', joined)
        self.assertNotIn("update-npm-${", joined)

    def test_the_workflow_passes_the_source_repo_branch_and_commit(self):
        # The footer and the patch links must name the branch this run really read: a
        # dispatch from a non-default branch would otherwise claim main with that
        # branch's commit.
        jobs = self.workflow()["jobs"]
        for job_name in ("generate", "check"):
            joined = "\n".join(str(step.get("run", "")) for step in self.steps_of(jobs[job_name]))
            self.assertIn("--source-repo", joined, job_name)
            self.assertIn('--source-branch "$GITHUB_REF_NAME"', joined, job_name)
            self.assertIn("--source-commit", joined, job_name)

    def test_the_pr_script_masks_the_token_and_announces_supersedes(self):
        text = self.PR_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("::add-mask::", text)
        self.assertIn("supersedes #", text)
        self.assertIn("--close-stale", text)


    def test_no_job_condition_uses_a_context_a_job_if_cannot_see(self):
        # GitHub rejected the whole workflow with "Unrecognized named-value: 'matrix'"
        # because the pr job's `if:` mentioned matrix.name. A job-level if can only see
        # github, needs, vars, inputs and always()/success()-style functions.
        forbidden = ("matrix", "env.", "env[", "secrets.", "steps.", "runner.", "strategy")
        for job_name, job in self.workflow()["jobs"].items():
            condition = str(job.get("if", ""))
            for token in forbidden:
                self.assertNotIn(token, condition, f"{job_name}: '{token}' cannot appear in a job-level if")

    def test_the_pr_matrix_is_data_handed_over_by_the_plan_job(self):
        jobs = self.workflow()["jobs"]
        pr = jobs["pr"]
        self.assertEqual(pr["strategy"]["matrix"], "${{ fromJSON(needs.plan.outputs.matrix) }}")
        self.assertIn("plan", pr["needs"])
        self.assertEqual(jobs["plan"]["outputs"]["matrix"], "${{ steps.pick.outputs.matrix }}")

    def test_the_plan_snippet_emits_the_matrix(self):
        import yaml

        workflow = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        run = [s for s in workflow["jobs"]["plan"]["steps"] if s.get("id") == "pick"][0]["run"]
        for target, expected in (("both", ["home", "repo"]), ("home", ["home"]), ("repo", ["repo"]), ("", ["home", "repo"])):
            with tempfile.TemporaryDirectory() as work:
                out = Path(work) / "gh-output"
                env = dict(
                    os.environ,
                    TARGET_HOME="RuyiRepo/RuyiRepo.github.io",
                    TARGET_REPO="RuyiRepo/ruyirepo",
                    GITHUB_OUTPUT=str(out),
                )
                proc = subprocess.run(
                    ["bash", "-c", run.replace("${{ inputs.target }}", target)],
                    env=env, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                line = out.read_text(encoding="utf-8").strip()
                self.assertTrue(line.startswith("matrix="), line)
                matrix = json.loads(line.split("=", 1)[1])
                self.assertEqual([entry["name"] for entry in matrix["include"]], expected)
                self.assertEqual(len({entry["file"] for entry in matrix["include"]}), len(expected))
                for entry in matrix["include"]:
                    self.assertIn("repo", entry)
                    self.assertTrue(entry["repo"].endswith(".github.io") or entry["repo"].endswith("ruyirepo"))

    def test_this_workflow_has_no_write_access_to_its_own_repository(self):
        # Every push goes through the bot's PAT to *other* repositories; the GITHUB_TOKEN
        # here must never be able to write this one.
        permissions = self.workflow()["permissions"]
        self.assertEqual(permissions, {"contents": "read"})

    def test_every_input_reference_names_a_declared_input(self):
        # `inputs.dry-run` parses as `inputs.dry - run`: a hyphen needs bracket syntax,
        # and the dotted form broke this file once. Underscored ids keep it impossible.
        import re

        import yaml

        text = self.WORKFLOW.read_text(encoding="utf-8")
        workflow = yaml.safe_load(text)
        dispatch = (workflow.get("on") or workflow.get(True))["workflow_dispatch"]
        declared = set(dispatch["inputs"])
        for line in text.splitlines():
            for expression in re.findall(r"\$\{\{(.+?)\}\}", line):
                for name in re.findall(r"\binputs\.([^\s.()]+)", expression):
                    self.assertIn(name, declared, f"undeclared input reference: inputs.{name}")
                    self.assertNotIn("-", name)

    def test_pyyaml_is_probed_before_it_is_installed(self):
        # A bare `pip install` fails on a PEP 668 image ("externally-managed-environment").
        text = self.WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("python3 -c 'import yaml' || python3 -m pip install --quiet pyyaml", text)

class PullRequestScriptTests(unittest.TestCase):
    """The PR script, run against a local bare repository and a stub ``gh``.

    This is the part of the automation that touches other people's repositories, so it
    is exercised here instead of trusted: a wrong branch name, a commit by the wrong
    identity, or a push when nothing changed would all be visible only in the target
    repository otherwise.
    """

    SCRIPT = ROOT / "scripts/ruyirepo_pr.sh"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

        # Two bare "target repositories": one already has data/npm.md, one has never
        # heard of it - the ordinary first run.
        self.bare = self.make_bare("target", {"data/npm.md": "old content\n"})
        self.bare_absent = self.make_bare("fresh", {"README.md": "# fresh\n"})
        self.bare_ignoring = self.make_bare(
            "ignoring", {"README.md": "# fresh\n", ".gitignore": "data/\n"}
        )

        # A stub gh: records every call, answers pr list from a file, pr create with a URL.
        self.gh_calls = self.root / "gh-calls.txt"
        self.gh_list_answer = self.root / "gh-list.json"
        self.gh_list_answer.write_text("[]", encoding="utf-8")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> {self.gh_calls}\n"
            "if [ \"$1 $2\" = 'pr list' ]; then cat " f"{self.gh_list_answer}; exit 0; fi\n"
            "if [ \"$1\" = 'api' ]; then printf 'true\\n'; exit 0; fi\n"
            "if [ \"$1 $2\" = 'pr create' ]; then printf 'https://github.com/o/r/pull/11\\n'; exit 0; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)

        self.source_dir = self.root / "sync-out"
        self.source_dir.mkdir()
        self.body = self.root / "body.md"
        self.body.write_text("body\n", encoding="utf-8")

    def make_bare(self, name: str, files: dict[str, str]) -> Path:
        """A bare repository named ``name`` whose main branch holds ``files``."""
        bare = self.root / f"{name}.git"
        seed = self.root / f"seed-{name}"
        seed.mkdir()
        for path, content in files.items():
            target = seed / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        for argv in (
            ["git", "init", "--quiet", "--bare", str(bare)],
            ["git", "-C", str(seed), "init", "--quiet", "-b", "main"],
            ["git", "-C", str(seed), "add", "-A"],
            ["git", "-C", str(seed), "-c", "user.name=seed", "-c", "user.email=seed@example.com",
             "commit", "--quiet", "-m", "seed"],
            ["git", "-C", str(seed), "remote", "add", "origin", str(bare)],
            ["git", "-C", str(seed), "push", "--quiet", "origin", "main"],
        ):
            subprocess.run(argv, check=True, capture_output=True)
        return bare

    def run_script(self, content: str, *extra: str, target: str = "target") -> subprocess.CompletedProcess:
        (self.source_dir / "npm.md").write_text(content, encoding="utf-8")
        env = {
            "PATH": f"{self.root / 'bin'}:{Path('/usr/bin')}:/bin",
            "HOME": str(self.root),
            "RUYI_SYNC_TOKEN": "tok-value-123",
            "RUYI_SYNC_BOT_NAME": "bot-account",
            "RUYI_SYNC_BOT_EMAIL": "bot-account@users.noreply.github.com",
            "RUYI_SYNC_ASSIGNEE": "CannedFish",
            "RUYI_SYNC_REVIEWERS": "CannedFish,bot-account",
            "RUYI_SYNC_REMOTE_BASE": f"file://{self.root}",
            "GITHUB_OUTPUT": str(self.root / "github-output.txt"),
        }
        return subprocess.run(
            [
                "bash", str(self.SCRIPT),
                "--target", target,
                "--path", "data/npm.md",
                "--file", "npm.md",
                "--source-dir", str(self.source_dir),
                "--body", str(self.body),
                "--branch", "update-npm-2026-11-30T03-00-00Z",
                "--label", "automation/npm-sync",
                *extra,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def branches(self, bare: Path | None = None) -> list[str]:
        out = subprocess.run(
            ["git", "-C", str(bare or self.bare), "for-each-ref", "--format=%(refname:short)", "refs/heads"],
            capture_output=True, text=True, check=True,
        )
        return out.stdout.split()

    def test_a_file_the_target_repository_does_not_have_yet_is_created(self):
        # The ordinary first run: the file is absent, so the change is an untracked file.
        # `git diff` does not see those, which made a real dispatch report "no diff" and
        # open no PR at all.
        proc = self.run_script("new content\n", target="fresh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("creating data/npm.md", proc.stdout)
        self.assertIn("update-npm-2026-11-30T03-00-00Z", self.branches(self.bare_absent))
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.bare_absent), "show",
                 "refs/heads/update-npm-2026-11-30T03-00-00Z:data/npm.md"],
                capture_output=True, text=True, check=True,
            ).stdout,
            "new content\n",
        )
        create = [c for c in self.gh_calls.read_text(encoding="utf-8").splitlines() if c.startswith("pr create")]
        self.assertTrue(create)

    def test_identical_content_opens_nothing(self):
        proc = self.run_script("old content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no diff", proc.stdout)
        self.assertEqual(self.branches(), ["main"])
        self.assertFalse(self.gh_calls.exists(), "gh was called even though nothing changed")

    def test_a_new_branch_carries_the_utc_datetime_and_the_bot_identity(self):
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("update-npm-2026-11-30T03-00-00Z", self.branches())

        show = subprocess.run(
            ["git", "-C", str(self.bare), "log", "--format=%an|%ae|%s",
             "refs/heads/update-npm-2026-11-30T03-00-00Z"],
            capture_output=True, text=True, check=True,
        )
        author, email, subject = show.stdout.strip().split("|", 2)
        self.assertEqual(author, "bot-account")
        self.assertEqual(email, "bot-account@users.noreply.github.com")
        self.assertTrue(subject.startswith("data(npm): update supported npm packages ("))
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.bare), "show",
                 "refs/heads/update-npm-2026-11-30T03-00-00Z:data/npm.md"],
                capture_output=True, text=True, check=True,
            ).stdout,
            "new content\n",
        )

    def test_the_pr_is_assigned_and_the_bot_is_not_asked_to_review_itself(self):
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("opened https://github.com/o/r/pull/11", proc.stdout)
        self.assertNotIn("tok-value-123", proc.stdout, "the token reached the log")
        calls = self.gh_calls.read_text(encoding="utf-8").splitlines()
        create = [c for c in calls if c.startswith("pr create")][0]
        # The PR is created with the minimum it needs; the attributes are applied after,
        # so a login that cannot see the target repository does not cost the run its PR.
        self.assertNotIn("--assignee", create)
        self.assertNotIn("--reviewer", create)
        edits = "\n".join(c for c in calls if c.startswith("pr edit"))
        self.assertIn("--add-assignee CannedFish", edits)
        self.assertIn("--add-label automation/npm-sync", edits)
        reviewer_line = [c for c in edits.splitlines() if "--add-reviewer" in c][0]
        self.assertIn("CannedFish", reviewer_line)
        self.assertNotIn("bot-account", reviewer_line)

    def test_a_failed_property_names_the_reason_gh_gave(self):
        # "could not apply assignee" alone does not say whether the token lacks a scope or
        # the login lacks access to the repository; gh's own words do.
        gh = self.root / "bin" / "gh"
        gh.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> " + str(self.gh_calls) + "\n"
            "if [ \"$1 $2\" = 'pr list' ]; then cat " + str(self.gh_list_answer) + "; exit 0; fi\n"
            "if [ \"$1 $2\" = 'pr create' ]; then printf 'https://github.com/o/r/pull/11\\n'; exit 0; fi\n"
            "printf 'HTTP 422: Validation Failed (https://api.github.com/graphql)\\n"
            "Assignee has no access to repository\\n' >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Assignee has no access to repository", proc.stdout)
        self.assertIn("::warning::could not apply", proc.stdout)

    def test_a_misconfigured_reviewer_does_not_cost_the_run_its_pr(self):
        # The stub gh fails every `pr edit`, the way GitHub does for a login that lacks
        # access to the target repository.
        gh = self.root / "bin" / "gh"
        gh.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> " + str(self.gh_calls) + "\n"
            "if [ \"$1 $2\" = 'pr list' ]; then cat " + str(self.gh_list_answer) + "; exit 0; fi\n"
            "if [ \"$1 $2\" = 'pr create' ]; then printf 'https://github.com/o/r/pull/11\\n'; exit 0; fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("opened https://github.com/o/r/pull/11", proc.stdout)
        self.assertIn("::warning::could not apply", proc.stdout)
        self.assertIn("update-npm-2026-11-30T03-00-00Z", self.branches())

    def test_an_open_previous_pr_is_named_as_superseded(self):
        self.gh_list_answer.write_text(
            '[{"number":7,"headRefName":"update-npm-2026-11-29T03-00-00Z","author":{"login":"bot-account"}}]',
            encoding="utf-8",
        )
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("supersedes #7", proc.stdout)
        calls = self.gh_calls.read_text(encoding="utf-8").splitlines()
        create = [c for c in calls if c.startswith("pr create")][0]
        # the body is handed over as a file, so the caller's own file stays untouched
        self.assertIn("--body-file", create)

    def test_close_stale_closes_the_previous_pr(self):
        self.gh_list_answer.write_text(
            '[{"number":7,"headRefName":"update-npm-2026-11-29T03-00-00Z","author":{"login":"bot-account"}}]',
            encoding="utf-8",
        )
        proc = self.run_script("new content\n", "--close-stale")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.gh_calls.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(c.startswith("pr close 7") for c in calls), calls)

    def test_the_default_leaves_the_previous_pr_open(self):
        self.gh_list_answer.write_text(
            '[{"number":7,"headRefName":"update-npm-2026-11-29T03-00-00Z","author":{"login":"bot-account"}}]',
            encoding="utf-8",
        )
        proc = self.run_script("new content\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.gh_calls.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(c.startswith("pr close") for c in calls), calls)

    def test_a_dry_run_pushes_nothing(self):
        proc = self.run_script("new content\n", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dry run", proc.stdout)
        self.assertEqual(self.branches(), ["main"])
        calls = self.gh_calls.read_text(encoding="utf-8") if self.gh_calls.exists() else ""
        self.assertFalse([c for c in calls.splitlines() if c.startswith("pr create")])
        self.assertFalse([c for c in calls.splitlines() if c.startswith("pr edit")])

    def test_a_dry_run_probes_whether_the_token_could_push(self):
        # A rehearsal should answer "would tomorrow's run work?", not only "can it
        # generate a file": read-only probes for write and pull request access.
        proc = self.run_script("new content\n", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("the token can push to target", proc.stdout)
        self.assertIn("the token can read pull requests in target", proc.stdout)

    def test_a_dry_run_without_push_access_says_so(self):
        gh = self.root / "bin" / "gh"
        gh.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> " + str(self.gh_calls) + "\n"
            "if [ \"$1\" = 'api' ]; then printf 'false\\n'; exit 0; fi\n"
            "if [ \"$1 $2\" = 'pr list' ]; then cat " + str(self.gh_list_answer) + "; exit 0; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)
        proc = self.run_script("new content\n", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("the token cannot push to target (permissions.push=false)", proc.stdout)
        self.assertIn("::warning::the token cannot push to target", proc.stdout)

    def test_a_target_repository_that_ignores_the_data_directory_says_so(self):
        proc = self.run_script("new content\n", target="ignoring")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ignores data/npm.md", proc.stderr)
        self.assertEqual(self.branches(self.bare_ignoring), ["main"])

    def test_a_missing_bot_identity_stops_before_touching_the_repository(self):
        (self.source_dir / "npm.md").write_text("new content\n", encoding="utf-8")
        env = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.root),
            "RUYI_SYNC_TOKEN": "tok",
            "RUYI_SYNC_REMOTE_BASE": f"file://{self.root}",
        }
        proc = subprocess.run(
            ["bash", str(self.SCRIPT), "--target", "target", "--path", "data/npm.md",
             "--file", "npm.md", "--source-dir", str(self.source_dir),
             "--body", str(self.body), "--branch", "update-npm-x"],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("RUYI_SYNC_BOT_NAME", proc.stderr)


class AnnotationTests(unittest.TestCase):
    """The check job's inline python, extracted from the workflow and run here."""

    def snippet(self) -> str:
        import yaml

        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/sync-ruyirepo.yml").read_text(encoding="utf-8")
        )
        runs = [s["run"] for s in workflow["jobs"]["check"]["steps"] if "run" in s]
        text = [r for r in runs if "::warning::" in r][0]
        return text.split("<<'PY'")[1].split("\nPY")[0]

    def test_it_announces_the_three_outcomes(self):
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "sync-out"
            out.mkdir()
            report = {
                "home": {"exists": True, "added": ["a@1.0.0"], "updated": [], "removed": [],
                         "unchanged": 2, "timestamp_only": False, "previous_updated_at": "1"},
                "repo": {"exists": True, "added": [], "updated": [], "removed": [],
                         "unchanged": 3, "timestamp_only": True, "previous_updated_at": "1"},
                "not_published": [{"name": "b", "version": "2.0.0"}],
                "registry_unchecked": ["c"],
                "skipped": [{"recipe": "d@1.0.0", "reason": "invalid recipe"}],
            }
            (out / "report.json").write_text(json.dumps(report), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-c", self.snippet()], cwd=work, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("::warning::npm home: +1 ~0 -0 rows would change", proc.stdout)
            self.assertIn("::notice::npm repo: no package changes (timestamp only)", proc.stdout)
            self.assertIn("b@2.0.0 is not served by the registry", proc.stdout)
            self.assertIn("registry lookup failed for c", proc.stdout)
            self.assertIn("d@1.0.0 left out - invalid recipe", proc.stdout)

    def test_a_missing_target_file_is_only_a_notice(self):
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "sync-out"
            out.mkdir()
            report = {"home": {"exists": False, "added": [], "updated": [], "removed": [],
                               "unchanged": 0, "timestamp_only": False, "previous_updated_at": None}}
            (out / "report.json").write_text(json.dumps(report), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-c", self.snippet()], cwd=work, capture_output=True, text=True, timeout=60
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("::notice::npm home: the target file does not exist yet", proc.stdout)
            self.assertNotIn("::warning::", proc.stdout)


class CliTests(unittest.TestCase):
    def run_cli(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/ruyirepo_sync.py"), *args],
            capture_output=True,
            text=True,
            timeout=120,
            env=None if env is None else {**os.environ, **env},
        )

    def npm_stub(self, root: Path, body: str, exit_code: int) -> dict:
        """A PATH with a fake ``npm`` that answers however the test needs."""
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        npm = bin_dir / "npm"
        npm.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' {body!r}\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        npm.chmod(0o755)
        return {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    def test_it_writes_the_two_files_and_a_report(self):
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "out"
            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--source-commit", FIXED_COMMIT,
                "--no-registry-check",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((out / "npm.json").is_file())
            self.assertTrue((out / "npm.md").is_file())
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            # One row per recipe. The expectation is derived from the tree - every
            # `.stat` is a recipe version - so a new recipe updates this number while a
            # recipe that silently stops producing a row still fails: the count is what
            # was written, and the right-hand side is what the tree declares.
            expected = len(sorted((ROOT / "packages").glob("**/.stat")))
            self.assertEqual(report["riscv64_rows"], expected)
            self.assertEqual(report["registry"], None)

    def test_a_run_that_would_publish_nothing_refuses_instead(self):
        # If the registry answers "not published" for every recipe, an empty list would
        # delete every row in both target repositories. That is almost certainly a
        # mirror problem, so the run stops and writes nothing.
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            out = root / "out"
            env = self.npm_stub(root, '{"error":{"code":"E404","summary":"not found"}}', 1)
            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--npm-cache", str(root / "cache"),
                env=env,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("refusing to publish an empty riscv64 list", proc.stderr)
            self.assertFalse((out / "npm.json").exists())

    def test_a_missing_target_file_means_the_pr_would_create_it(self):
        # The workflow clones a repository where npm.json may not exist yet; that is the
        # first run, not an error.
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "out"
            missing = Path(work) / "does-not-exist.json"
            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--no-registry-check",
                "--existing-json", str(missing),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("would be created", proc.stdout)
            body = (out / "pr-body-home.md").read_text(encoding="utf-8")
            self.assertIn("creates it", body)

    def test_the_summary_and_the_pr_body_exist_when_comparing(self):
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "out"
            out.mkdir()
            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--source-commit", FIXED_COMMIT,
                "--no-registry-check",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            older = json.loads((out / "npm.json").read_text(encoding="utf-8"))
            older["updated_at"] = "1796000000"
            existing = Path(work) / "npm.json"
            existing.write_text(json.dumps(older, indent=2) + "\n", encoding="utf-8")
            summary = Path(work) / "summary.md"

            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--source-commit", FIXED_COMMIT,
                "--no-registry-check",
                "--existing-json", str(existing),
                "--summary", str(summary),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("timestamp only", proc.stdout)
            body = (out / "pr-body-home.md").read_text(encoding="utf-8")
            self.assertIn("No package changes", body)
            self.assertIn("previous timestamp", body)
            self.assertIn("timestamp only", summary.read_text(encoding="utf-8"))

    def test_a_package_change_is_named_in_the_pr_body(self):
        with tempfile.TemporaryDirectory() as work:
            out = Path(work) / "out"
            out.mkdir()
            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--source-commit", FIXED_COMMIT,
                "--no-registry-check",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            older = json.loads((out / "npm.json").read_text(encoding="utf-8"))
            older["supportedSoftware"]["riscv64"] = older["supportedSoftware"]["riscv64"][:1]
            existing = Path(work) / "npm.json"
            existing.write_text(json.dumps(older, indent=2) + "\n", encoding="utf-8")

            proc = self.run_cli(
                "--out-dir", str(out),
                "--updated-at", str(FIXED_STAMP),
                "--source-commit", FIXED_COMMIT,
                "--no-registry-check",
                "--existing-json", str(existing),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            body = (out / "pr-body-home.md").read_text(encoding="utf-8")
            self.assertIn("added", body)
            self.assertIn("`rolldown@1.3.3`", body)
            self.assertNotIn("No package changes", body)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
