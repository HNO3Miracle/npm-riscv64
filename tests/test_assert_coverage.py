#!/usr/bin/env python3
"""Tests for the static-coverage gate (CX9).

The gate exists because ``covers:`` is a claim about where a build runs, and the only
honest proof is the bytes: no ``PT_INTERP``, no ``DT_NEEDED``. These tests build ELF
headers by hand so the check is exercised without a riscv64 toolchain, and they include
the case the gate is for - a dynamically linked artifact under a two-libc claim.
"""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import assert_coverage as ac  # noqa: E402

PT_INTERP = 3
PT_DYNAMIC = 2
DT_NEEDED = 1


def elf_bytes(*, interp: bool = False, needed: bool = False) -> bytes:
    """A minimal 64-bit LE ELF whose only interesting properties are interp/needed."""
    phdrs: list[bytes] = []
    count = 1 + (1 if interp else 0) + (1 if needed else 0)
    payload_offset = 64 + 56 * count
    if interp:
        phdrs.append(struct.pack("<IIQQQQQQ", PT_INTERP, 4, payload_offset, 0, 0, 4, 4, 1))
    if needed:
        dynamic_offset = payload_offset + (4 if interp else 0)
        phdrs.append(struct.pack("<IIQQQQQQ", PT_DYNAMIC, 6, dynamic_offset, 0, 0, 32, 32, 8))
    # A PT_LOAD so the header looks like a real executable rather than a stub.
    phdrs.append(struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, payload_offset, payload_offset, 0x1000))
    body = b""
    if interp:
        body += b"ld-m"
    if needed:
        body += struct.pack("<qQ", DT_NEEDED, 1) + struct.pack("<qQ", 0, 0)
    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # little endian
    header[6] = 1
    struct.pack_into("<HHIQQQIHHHHHH", header, 16, 2, 243, 1, 0, 64, 0, 0, 64, 56, len(phdrs), 64, 0, 0)
    return bytes(header) + b"".join(phdrs) + body


STAT = """\
upstream:
  repo: https://github.com/example/demo
  ref: v1.0.0

artifacts:
  musl: out/vendor/*.bin

npm_publish:
  - role: platform
    name: demo
    version: 1.0.0-linux-riscv64
    dir: out

variants: [musl]
covers: [glibc, musl]
"""


class ElfStaticTests(unittest.TestCase):
    def test_a_static_artifact_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bin"
            path.write_bytes(elf_bytes())
            self.assertIsNone(ac.elf_is_static(path))

    def test_an_interpreted_artifact_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bin"
            path.write_bytes(elf_bytes(interp=True))
            self.assertIn("PT_INTERP", ac.elf_is_static(path))

    def test_an_artifact_that_names_a_shared_library_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bin"
            path.write_bytes(elf_bytes(needed=True))
            self.assertIn("DT_NEEDED", ac.elf_is_static(path))

    def test_a_non_elf_file_is_rejected_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bin"
            path.write_text("not an elf")
            self.assertIn("not an ELF", ac.elf_is_static(path))


class CoverageGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        recipe = self.root / "packages" / "demo" / "1.0.0"
        (recipe / "out" / "vendor").mkdir(parents=True)
        (recipe / ".stat").write_text(STAT)
        self.tree = recipe

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_static_build_may_claim_two_libcs(self):
        (self.tree / "out" / "vendor" / "codex.bin").write_bytes(elf_bytes())
        problems = ac.check(self.root / "packages", "demo", "1.0.0", self.tree)
        self.assertEqual(problems, [])

    def test_a_dynamic_build_may_not_claim_the_other_libc(self):
        (self.tree / "out" / "vendor" / "codex.bin").write_bytes(elf_bytes(interp=True))
        problems = ac.check(self.root / "packages", "demo", "1.0.0", self.tree)
        self.assertTrue(problems)
        self.assertIn("not static", problems[0])
        self.assertIn("glibc", problems[0])

    def test_metadata_files_in_the_artifact_set_are_not_judged(self):
        # A published payload is a package, not a pile of binaries: codex ships a
        # codex-package.json next to its binaries. Only ELF files claim a loader.
        (self.tree / "out" / "vendor" / "codex.bin").write_bytes(elf_bytes())
        (self.tree / "out" / "vendor" / "codex-package.json").write_text("{}\n")
        self.assertEqual(ac.check(self.root / "packages", "demo", "1.0.0", self.tree), [])

    def test_an_artifact_set_without_any_elf_cannot_prove_the_claim(self):
        # The other half of the rule above: skipping metadata must not turn the gate into
        # a no-op when the package really ships nothing but metadata.
        (self.tree / "out" / "vendor" / "codex-package.json").write_text("{}\n")
        # A glob wide enough to match the metadata file is what makes this reachable: with
        # a *.bin glob the failure would be "nothing matches", a different (also correct)
        # answer to a different question.
        (self.tree / ".stat").write_text(STAT.replace("out/vendor/*.bin", "out/vendor/**"))
        problems = ac.check(self.root / "packages", "demo", "1.0.0", self.tree)
        self.assertTrue(problems)
        self.assertIn("no ELF file", problems[0])

    def test_a_tree_without_the_artifact_cannot_prove_the_claim(self):
        problems = ac.check(self.root / "packages", "demo", "1.0.0", self.tree)
        self.assertTrue(problems)
        self.assertIn("cannot prove", problems[0])

    def test_a_recipe_without_extra_coverage_is_not_inspected(self):
        recipe = self.root / "packages" / "demo" / "1.0.0"
        (recipe / ".stat").write_text(STAT.replace("covers: [glibc, musl]\n", ""))
        self.assertEqual(ac.check(self.root / "packages", "demo", "1.0.0", self.tree), [])

    def test_the_cli_fails_loudly_when_the_claim_is_unbacked(self):
        (self.tree / "out" / "vendor" / "codex.bin").write_bytes(elf_bytes(interp=True))
        result = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "assert_coverage.py"),
                "--pkg",
                "demo",
                "--ver",
                "1.0.0",
                "--tree",
                str(self.tree),
                "--root",
                str(self.root),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not backed by the bytes", result.stderr)


if __name__ == "__main__":
    unittest.main()
