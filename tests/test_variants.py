#!/usr/bin/env python3
"""Tests for the ABI variant model (.dsh/plan.md D43, V1-V9).

One recipe directory can now produce one binary per C library. Everything downstream -
the matrix, the artifact names, the test image, the hardware dispatch, the published
file set - is derived from a single declaration, so these tests are mostly about the
declaration and its checks: a recipe that says "musl" and a recipe that can only build
glibc have to be told apart before a job runs, not after a package is published.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import recipe_lib as rl  # noqa: E402


BASE_STAT = """\
upstream:
  repo: https://github.com/example/demo
  ref: v1.0.0

artifacts:
{artifacts}

npm_publish:
{publish}
"""


def stat_of(artifacts="  path: build/Release/*.node", publish=None, extra=""):
    """A minimal recipe with the artifact and publish blocks under test."""
    publish_text = publish or """\
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    generate_manifest: true"""
    import yaml

    text = BASE_STAT.format(artifacts=artifacts, publish=publish_text) + extra
    return yaml.safe_load(text)


def problems(stat: dict) -> list[str]:
    """Validate a stat as if it were the recipe at packages/demo/1.0.0."""
    target = rl.Target(pkg="demo", ver="1.0.0", path=Path("packages/demo/1.0.0"))
    return rl.validate_stat(target, stat)


class VariantsOfTests(unittest.TestCase):
    def test_an_absent_field_means_glibc(self):
        self.assertEqual(rl.variants_of({}), ["glibc"])

    def test_a_declared_list_is_normalised_to_fixed_order(self):
        self.assertEqual(rl.variants_of({"variants": ["musl", "glibc"]}), ["glibc", "musl"])

    def test_an_unknown_name_is_not_an_abi(self):
        # Dropped here, rejected by the check: silently building it would be worse.
        self.assertEqual(rl.variants_of({"variants": ["uclibc"]}), ["glibc"])

    def test_a_single_string_is_tolerated_by_the_model(self):
        self.assertEqual(rl.variants_of({"variants": "musl"}), ["musl"])


class ArtifactShapesTests(unittest.TestCase):
    def test_the_legacy_path_shape_is_one_abi(self):
        self.assertEqual(
            rl.artifacts_globs({"artifacts": {"path": "build/*.node"}}), {"glibc": "build/*.node"}
        )

    def test_a_per_variant_shape_is_read_per_variant(self):
        stat = {"artifacts": {"glibc": "g/*.glibc.node", "musl": "m/*.musl.node"}}
        self.assertEqual(rl.artifact_glob(stat, "musl"), "m/*.musl.node")
        self.assertEqual(rl.artifact_glob(stat, "glibc"), "g/*.glibc.node")

    def test_a_single_variant_answers_for_its_only_glob(self):
        self.assertEqual(rl.artifact_glob({"artifacts": {"path": "x/*.node"}}, "glibc"), "x/*.node")

    def test_a_missing_variant_has_no_glob(self):
        stat = {"artifacts": {"glibc": "g/*.node", "musl": "m/*.node"}}
        self.assertEqual(rl.artifact_glob(stat, "uclibc"), "")


class VariantsValidationTests(unittest.TestCase):
    """The six rules of the plan's §5.7, one test per way of getting it wrong."""

    def test_a_recipe_without_variants_is_valid(self):
        self.assertEqual(problems(stat_of()), [])

    def test_a_two_variant_recipe_with_two_globs_is_valid(self):
        stat = stat_of(
            artifacts="  glibc: prebuilds/linux-riscv64/*.glibc.node\n  musl: prebuilds/linux-riscv64/*.musl.node",
            extra="variants: [glibc, musl]\n",
        )
        self.assertEqual(problems(stat), [])

    def test_an_unknown_abi_is_rejected(self):
        self.assertTrue(
            any("not supported" in p for p in problems(stat_of(extra="variants: [uclibc]\n")))
        )

    def test_a_reversed_order_is_rejected(self):
        messages = problems(stat_of(extra="variants: [musl, glibc]\n"))
        self.assertTrue(any("fixed order" in p for p in messages), messages)

    def test_a_repeated_abi_is_rejected(self):
        messages = problems(stat_of(extra="variants: [glibc, glibc]\n"))
        self.assertTrue(any("repeats" in p for p in messages), messages)

    def test_a_declared_variant_without_a_glob_is_rejected(self):
        # The job would run and upload nothing: "green and shipping nothing".
        stat = stat_of(
            artifacts="  glibc: prebuilds/*.glibc.node",
            extra="variants: [glibc, musl]\n",
        )
        self.assertTrue(any("no glob for it" in p for p in problems(stat)), problems(stat))

    def test_one_glob_for_two_variants_is_rejected(self):
        stat = stat_of(extra="variants: [glibc, musl]\n")
        self.assertTrue(any("covers one ABI" in p for p in problems(stat)), problems(stat))

    def test_an_undeclared_abi_in_the_artifacts_is_rejected(self):
        stat = stat_of(
            artifacts="  glibc: prebuilds/*.glibc.node\n  musl: prebuilds/*.musl.node",
            extra="variants: [glibc]\n",
        )
        self.assertTrue(any("the matrix would never build it" in p for p in problems(stat)))

    def test_a_glob_naming_the_wrong_abi_is_rejected(self):
        # The musl job would upload the glibc file and look successful.
        stat = stat_of(
            artifacts="  glibc: prebuilds/*.node\n  musl: prebuilds/*.glibc.node",
            extra="variants: [glibc, musl]\n",
        )
        self.assertTrue(any("names the glibc ABI" in p for p in problems(stat)), problems(stat))

    def test_both_artifact_shapes_at_once_is_rejected(self):
        stat = stat_of(artifacts="  path: a/*.node\n  musl: b/*.node", extra="variants: [glibc, musl]\n")
        self.assertTrue(any("not both" in p for p in problems(stat)))

    def test_a_list_libc_is_rejected(self):
        # Two ABIs are two publish targets; one platform package is one ABI.
        stat = stat_of(
            publish="""\
  - role: binding
    name: "@demo/binding"
    version: 1.0.0
    dir: out/binding
    os: linux
    cpu: riscv64
    libc: [glibc, musl]
    main: binding.node"""
        )
        self.assertTrue(any("single ABI, not a list" in p for p in problems(stat)), problems(stat))

    def test_a_libc_outside_the_declaration_is_rejected(self):
        stat = stat_of(
            publish="""\
  - role: binding
    name: "@demo/binding"
    version: 1.0.0
    dir: out/binding
    os: linux
    cpu: riscv64
    libc: musl
    main: binding.node"""
        )
        self.assertTrue(any("is not in variants" in p for p in problems(stat)), problems(stat))

    def test_an_overlay_with_an_abi_tag_is_rejected(self):
        # node-gyp-build ignores "linux-riscv64-musl/": the file would be published and
        # never loaded (measured 2026-12-02).
        stat = stat_of(
            publish="""\
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    kind: upstream-tarball
    base:
      kind: upstream-tarball
      url: https://registry.npmjs.org/demo/-/demo-1.0.0.tgz
      integrity: sha512-AAAA
    overlay: [prebuilds/linux-riscv64-musl]"""
        )
        self.assertTrue(any("carries an ABI tag" in p for p in problems(stat)), problems(stat))

    def test_a_wrapper_may_not_reference_an_unpublished_platform_package(self):
        stat = stat_of(
            publish="""\
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    generate_manifest: true
    optional_dependencies: ["@demo/binding-linux-riscv64-musl"]"""
        )
        self.assertTrue(
            any("does not publish" in p for p in problems(stat)), problems(stat)
        )

    def test_a_wrapper_referencing_a_published_platform_package_is_valid(self):
        stat = stat_of(
            artifacts="  glibc: out/binding-glibc/*.node\n  musl: out/binding-musl/*.node",
            publish="""\
  - role: binding
    name: "@demo/binding-linux-riscv64-musl"
    version: 1.0.0
    dir: out/binding-musl
    os: linux
    cpu: riscv64
    libc: musl
    main: binding.node
  - role: main
    name: demo
    version: 1.0.0
    dir: .
    generate_manifest: true
    optional_dependencies: ["@demo/binding-linux-riscv64-musl"]""",
            extra="variants: [glibc, musl]\n",
        )
        self.assertEqual(problems(stat), [])

    def test_physical_variants_must_be_declared(self):
        stat = stat_of(
            extra="""\
variants: [glibc]
physical:
  registry: https://example.com/group
  auth: none
  source: registry
  variants: [glibc, musl]
"""
        )
        messages = problems(stat)
        self.assertTrue(any("must be a subset" in p for p in messages), messages)


class CoversModelTests(unittest.TestCase):
    """``covers`` widens the platform labels without widening what we build (CX9)."""

    def test_an_absent_field_covers_exactly_the_variants(self):
        self.assertEqual(rl.covers_of({} ), ["glibc"])
        self.assertEqual(rl.covers_of({"variants": ["musl"]}), ["musl"])

    def test_the_field_widens_beyond_the_built_variants(self):
        stat = {"variants": ["musl"], "covers": ["glibc", "musl"]}
        self.assertEqual(rl.covers_of(stat), ["glibc", "musl"])

    def test_order_is_the_fixed_abi_order_not_the_declared_one(self):
        stat = {"variants": ["musl"], "covers": ["musl", "glibc"]}
        self.assertEqual(rl.covers_of(stat), ["glibc", "musl"])

    def test_the_variants_are_always_covered_even_if_the_field_omits_one(self):
        # The model stays usable; validate_covers is what rejects the declaration.
        stat = {"variants": ["glibc", "musl"], "covers": ["glibc"]}
        self.assertEqual(rl.covers_of(stat), ["glibc", "musl"])


class CoversValidationTests(unittest.TestCase):
    def test_a_single_musl_build_covering_both_libcs_is_valid(self):
        stat = stat_of(
            artifacts="  musl: out/vendor/riscv64gc-unknown-linux-musl/**",
            extra="variants: [musl]\ncovers: [glibc, musl]\ntoolchain: cross\n",
        )
        self.assertEqual(problems(stat), [])

    def test_a_string_is_rejected(self):
        messages = problems(stat_of(extra="covers: musl\n"))
        self.assertTrue(any("must be a list" in m for m in messages), messages)

    def test_an_unknown_abi_is_rejected(self):
        messages = problems(stat_of(extra="covers: [uclibc]\n"))
        self.assertTrue(any("not supported" in m for m in messages), messages)

    def test_dropping_a_built_variant_is_rejected(self):
        stat = stat_of(
            artifacts="  glibc: prebuilds/linux-riscv64/*.glibc.node\n  musl: prebuilds/linux-riscv64/*.musl.node",
            extra="variants: [glibc, musl]\ncovers: [glibc]\n",
        )
        messages = problems(stat)
        self.assertTrue(any("drops ['musl']" in m for m in messages), messages)

    def test_a_reversed_order_is_rejected(self):
        messages = problems(stat_of(extra="covers: [musl, glibc]\n"))
        self.assertTrue(any("fixed order" in m for m in messages), messages)

    def test_hardware_may_verify_one_of_the_covered_abis(self):
        stat = stat_of(
            artifacts="  musl: out/vendor/riscv64gc-unknown-linux-musl/**",
            extra=(
                "variants: [musl]\ncovers: [glibc, musl]\ntoolchain: cross\n"
                "physical:\n  registry: https://example.com/npm\n  variants: [glibc]\n"
            ),
        )
        self.assertEqual(problems(stat), [])

    def test_hardware_may_not_verify_an_abi_nothing_covers(self):
        # glibc-only recipe claiming to verify musl hardware: nothing builds or covers it.
        stat = stat_of(
            extra="physical:\n  registry: https://example.com/npm\n  variants: [musl]\n"
        )
        messages = problems(stat)
        self.assertTrue(any("cannot verify an ABI this recipe does not build" in m for m in messages), messages)


class ArtifactNameTests(unittest.TestCase):
    def test_the_name_says_which_abi_it_holds(self):
        target = rl.Target(pkg="demo", ver="1.0.0", path=Path("."), variant="musl")
        self.assertEqual(target.artifact_name, "demo-1.0.0-riscv64-musl")

    def test_the_recipe_level_name_has_no_variant(self):
        # What the publish job collects: one name for the recipe, whatever it built.
        target = rl.Target(pkg="@scope/demo", ver="1.0.0", path=Path("."), variant="musl")
        self.assertEqual(target.recipe_artifact_name, "scope-demo-1.0.0-riscv64")

    def test_ident_is_plain_for_the_default_variant(self):
        plain = rl.Target(pkg="demo", ver="1.0.0", path=Path("."))
        musl = rl.Target(pkg="demo", ver="1.0.0", path=Path("."), variant="musl")
        self.assertEqual(plain.ident, "demo@1.0.0")
        self.assertEqual(musl.ident, "demo@1.0.0 [musl]")
        self.assertEqual(musl.recipe_ident, "demo@1.0.0")


class ExpansionTests(unittest.TestCase):
    def test_a_recipe_without_variants_is_one_target(self):
        stat = stat_of()
        self.assertEqual(rl.variants_of(stat), ["glibc"])

    def test_two_variants_are_two_targets_in_fixed_order(self):
        stat = {"variants": ["musl", "glibc"]}
        variants = rl.variants_of(stat)
        self.assertEqual(variants, ["glibc", "musl"])

    # ----------------------------------------------------------------------
    # the hardware side: one runner, one runtime
    # ----------------------------------------------------------------------

    def test_physical_variants_default_to_every_declared_abi(self):
        stat = {"variants": ["glibc", "musl"], "physical": {"registry": "https://r/"}}
        self.assertEqual(rl.physical_variants_of(stat), ["glibc", "musl"])

    def test_physical_variants_can_be_scoped_to_one_abi(self):
        stat = {
            "variants": ["glibc", "musl"],
            "physical": {"registry": "https://r/", "variants": ["glibc"]},
        }
        self.assertEqual(rl.physical_variants_of(stat), ["glibc"])

    def test_without_a_physical_section_the_recipe_has_no_scope(self):
        # No physical section means no hardware run at all, so the list is what the
        # recipe declares; validate_physical requires a registry when it exists.
        self.assertEqual(rl.physical_variants_of({"variants": ["musl"]}), ["musl"])

    def test_the_scope_keeps_the_declared_order(self):
        stat = {
            "variants": ["musl", "glibc"],
            "physical": {"registry": "https://r/", "variants": ["musl", "glibc"]},
        }
        self.assertEqual(rl.physical_variants_of(stat), ["glibc", "musl"])

    def test_the_real_recipes_verify_glibc_and_say_musl_is_not_verified(self):
        packages = Path(__file__).resolve().parent.parent / "packages"
        for target in rl.variant_targets(packages):
            stat = rl.load_stat(target)
            physical = rl.physical_variants_of(stat)
            self.assertTrue(physical, target.ident)
            # Their hardware runner is a glibc box: claiming musl there would be a
            # green light nobody earned.
            self.assertEqual(
                physical, ["glibc"], f"{target.ident} must not claim a musl hardware run"
            )

    def test_the_real_recipes_expand_to_their_declared_abis(self):
        # The real recipes are the load-bearing check: whatever they declare is what the
        # matrix will run, so a recipe that gained musl without a musl glob (or the
        # reverse) shows up here rather than in CI.
        packages = Path(__file__).resolve().parent.parent / "packages"
        targets = rl.variant_targets(packages)
        self.assertTrue(targets)
        declared: dict[str, set[str]] = {}
        for target in targets:
            declared.setdefault(f"{target.pkg}@{target.ver}", set()).add(target.variant)
        self.assertTrue(all(variants for variants in declared.values()), declared)
        # Every recipe must at least keep the ABI it was built for before variants
        # existed - losing glibc would silently unpublish working support. A recipe may
        # stop *building* glibc only if it covers it with a single static build (CX9),
        # which is a different way of keeping the support rather than dropping it.
        covered: dict[str, set[str]] = {}
        for target in targets:
            covered.setdefault(f"{target.pkg}@{target.ver}", set()).update(
                rl.covers_of(rl.load_stat(target))
            )
        for ident, variants in declared.items():
            self.assertTrue(
                "glibc" in variants or "glibc" in covered.get(ident, set()),
                f"{ident} neither builds nor covers glibc",
            )


if __name__ == "__main__":
    unittest.main()
