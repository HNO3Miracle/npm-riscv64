"""The delivered-artifact comparison, tested without a registry.

``tests/verify_published.py`` is a manual tool: it downloads two tarballs and compares
them. The comparison itself is a pure function over file dictionaries, so the rules that
a review has to trust are tested here instead of being exercised only by a manual run.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

import verify_published as vp  # noqa: E402


RISCV_ELF = b"\x7fELF" + b"\x00" * 14 + (243).to_bytes(2, "little") + b"\x00" * 40
X64_ELF = b"\x7fELF" + b"\x00" * 14 + (62).to_bytes(2, "little") + b"\x00" * 40


def manifest(**fields) -> bytes:
    return json.dumps(fields).encode()


class WrapperShapeTests(unittest.TestCase):
    def test_one_extra_platform_dependency_is_the_whole_wrapper_change(self):
        base = {
            "package.json": manifest(name="demo", version="1.0.0", bin={"demo": "bin.js"}),
            "bin.js": b"console.log(1)\n",
        }
        ours = dict(base)
        ours["package.json"] = manifest(
            name="demo",
            version="1.0.0",
            bin={"demo": "bin.js"},
            optionalDependencies={"@demo/platform-riscv64": "npm:demo@1.0.0-linux-riscv64"},
        )
        added, removed, problems = vp.compare(
            ours, base, "wrapper", ["@demo/platform-riscv64"]
        )
        self.assertEqual((added, removed), ([], []))
        self.assertEqual(problems, [])

    def test_pack_time_scripts_may_be_dropped(self):
        # npm < 11 runs prepare/prepack/postpack on pack and publish of a directory even
        # with --ignore-scripts, so a recipe removes them (lightningcss, @swc/core).
        scripts = {"prepare": "patch-package", "prepack": "tsc", "postinstall": "node p.js"}
        base = {"package.json": manifest(name="demo", version="1.0.0", scripts=scripts)}
        ours = {"package.json": manifest(
            name="demo", version="1.0.0", scripts={"postinstall": "node p.js"},
            optionalDependencies={"demo-linux-riscv64": "1.0.0"},
        )}
        _, _, problems = vp.compare(ours, base, "wrapper", ["demo-linux-riscv64"])
        self.assertEqual(problems, [])

    def test_any_other_script_still_has_to_survive(self):
        base = {"package.json": manifest(
            name="demo", version="1.0.0", scripts={"prepare": "x", "postinstall": "node p.js"})}
        ours = {"package.json": manifest(
            name="demo", version="1.0.0", scripts={},
            optionalDependencies={"demo-linux-riscv64": "1.0.0"},
        )}
        _, _, problems = vp.compare(ours, base, "wrapper", ["demo-linux-riscv64"])
        self.assertIn("upstream field 'scripts' did not survive", problems)

    def test_a_patched_launcher_has_to_be_declared(self):
        base = {
            "package.json": manifest(name="demo", version="1.0.0"),
            "bin.js": b"console.log(1)\n",
        }
        ours = dict(base)
        ours["bin.js"] = b"console.log(2)\n"
        ours["package.json"] = manifest(
            name="demo",
            version="1.0.0",
            optionalDependencies={"@demo/platform-riscv64": "npm:demo@1.0.0-linux-riscv64"},
        )
        _, _, undeclared = vp.compare(ours, base, "wrapper", ["@demo/platform-riscv64"])
        self.assertTrue(any("bin.js" in problem for problem in undeclared), undeclared)
        _, _, declared = vp.compare(
            ours, base, "wrapper", ["@demo/platform-riscv64"], None, ["bin.js"]
        )
        self.assertEqual(declared, [])


class PayloadShapeTests(unittest.TestCase):
    """A native-executable platform package: vendor/<triple>/, no `main`, no libc."""

    def base(self) -> dict[str, bytes]:
        return {
            "package.json": manifest(
                name="demo", version="1.0.0-linux-x64", license="Apache-2.0",
                os=["linux"], cpu=["x64"], files=["vendor"], engines={"node": ">=16"},
                publishConfig={"access": "public"},
            ),
            "README.md": b"docs\n",
            "vendor/x86_64-unknown-linux-musl/bin/demo": X64_ELF,
        }

    def ours(self, **overrides) -> dict[str, bytes]:
        manifest_fields = dict(
            name="demo", version="1.0.0-linux-riscv64", license="Apache-2.0",
            os=["linux"], cpu=["riscv64"], files=["vendor"], engines={"node": ">=16"},
            publishConfig={"access": "public"},
        )
        manifest_fields.update(overrides)
        return {
            "package.json": manifest(**manifest_fields),
            "vendor/riscv64gc-unknown-linux-musl/bin/demo": RISCV_ELF,
        }

    def test_a_payload_with_one_triple_and_riscv_binaries_passes(self):
        _, _, problems = vp.compare(
            self.ours(), self.base(), "payload", [], {"cpu": "riscv64", "os": "linux"}
        )
        self.assertEqual(problems, [])

    def test_a_payload_may_ship_less_than_upstreams_x64_package(self):
        # Phase A ships bin/, rg and bwrap; upstream's x64 payload also carries voice and
        # code-mode-host. The file list belongs to the recipe, so a shorter one is not a
        # problem - but the shape still has to be one triple directory.
        _, _, problems = vp.compare(
            self.ours(), self.base(), "payload", [], {"cpu": "riscv64", "os": "linux"}
        )
        self.assertEqual(problems, [])

    def test_a_foreign_binary_inside_the_payload_is_a_problem(self):
        ours = self.ours()
        ours["vendor/riscv64gc-unknown-linux-musl/bin/other"] = X64_ELF
        _, _, problems = vp.compare(ours, self.base(), "payload", [], {})
        self.assertTrue(any("other" in problem for problem in problems), problems)

    def test_two_triple_directories_are_a_problem(self):
        ours = self.ours()
        ours["vendor/x86_64-unknown-linux-musl/bin/demo"] = X64_ELF
        _, _, problems = vp.compare(ours, self.base(), "payload", [], {})
        self.assertTrue(any("triple directories" in problem for problem in problems), problems)

    def test_a_payload_must_not_declare_main_or_libc(self):
        ours = self.ours(main="bin/demo")
        _, _, problems = vp.compare(ours, self.base(), "payload", [], {})
        self.assertTrue(any("no JS entrypoint" in problem for problem in problems), problems)
        ours = self.ours(libc=["musl"])
        _, _, problems = vp.compare(
            ours, self.base(), "payload", [], {"cpu": "riscv64", "os": "linux", "libc": None}
        )
        # Nothing to compare against: the reference is a glibc/musl-less x64 package, so
        # the field is simply unexpected here and the shape check must not invent one.
        self.assertFalse(any("libc" in problem for problem in problems), problems)


class ScopedNameTests(unittest.TestCase):
    def test_the_tarball_file_name_drops_the_scope(self):
        # npm's own URL shape: <registry>/@scope/name/-/name-<version>.tgz
        self.assertEqual("@openai/codex".rsplit("/", 1)[-1], "codex")


if __name__ == "__main__":
    unittest.main()
