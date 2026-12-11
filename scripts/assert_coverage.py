#!/usr/bin/env python3
"""Assert the artifacts that claim extra coverage really are static.

``covers:`` widens the riscv64 platform labels a version carries without widening what
we build (CX9): one statically linked musl build runs on a glibc userspace too, so a
single platform package legitimately carries both labels. The claim is only true for a
*static* artifact - a dynamically linked musl superbuild would need the musl loader and
would break on a glibc host exactly where the homepage promised it would work.

So this gate is deliberately narrower than .stat validation: it opens the built files and
refuses to publish extra coverage unless every artifact has no ``PT_INTERP`` and no
``DT_NEEDED``. YAML cannot prove that; the bytes can.

Run it twice, on purpose: in the test step (where the artifact was just built) and at
publish time against the assembled tree, because the tree is what ships.

Usage::

    assert_coverage.py --pkg @openai/codex --ver 0.174.0 --tree out/platform-riscv64
"""

from __future__ import annotations

import argparse
import glob
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recipe_lib as rl  # noqa: E402

#: Where recipes live, relative to the repository root.
PACKAGES_DIR = "packages"

PT_LOAD = 1
PT_DYNAMIC = 2
PT_INTERP = 3
DT_NEEDED = 1


def elf_is_static(path: Path) -> str | None:
    """``None`` when the file is a static ELF, else the reason it is not.

    Read straight from the headers rather than through ``readelf`` so the check runs on
    the build host, in a container, and on a runner without the toolchain - the only
    thing it needs is the file itself. ``PT_INTERP`` is the loader a kernel would start,
    and ``DT_NEEDED`` is the libraries that loader would open; a static binary has
    neither, and that is the whole definition this gate needs.
    """
    try:
        with path.open("rb") as handle:
            header = handle.read(64)
            if len(header) < 64 or header[:4] != b"\x7fELF":
                return "not an ELF file"
            if header[4] != 2:
                return "not a 64-bit ELF (this gate only knows 64-bit headers)"
            if header[5] != 1:
                return "not little-endian (this gate only knows LE headers)"
            (e_phoff,) = struct.unpack_from("<Q", header, 32)
            (e_phentsize,) = struct.unpack_from("<H", header, 54)
            (e_phnum,) = struct.unpack_from("<H", header, 56)
            if e_phentsize != 56 or not e_phnum:
                return "no program headers"
            for index in range(e_phnum):
                offset = e_phoff + index * e_phentsize
                handle.seek(offset)
                phdr = handle.read(56)
                if len(phdr) < 56:
                    return "truncated program headers"
                (p_type,) = struct.unpack_from("<I", phdr, 0)
                if p_type == PT_INTERP:
                    return "PT_INTERP present: the kernel would start a dynamic loader"
                if p_type == PT_DYNAMIC:
                    (p_offset,) = struct.unpack_from("<Q", phdr, 8)
                    (p_filesz,) = struct.unpack_from("<Q", phdr, 32)
                    handle.seek(p_offset)
                    dynamic = handle.read(p_filesz)
                    for at in range(0, len(dynamic) - 16 + 1, 16):
                        (d_tag, d_val) = struct.unpack_from("<qQ", dynamic, at)
                        if d_tag == DT_NEEDED:
                            return "DT_NEEDED present: it would dlopen a shared library"
    except OSError as exc:
        return f"unreadable: {exc}"
    return None


def _is_elf(path: Path) -> bool:
    """Whether the file starts with the ELF magic (a cheap read, no headers involved)."""
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def matches(tree: Path, pattern: str) -> list[Path]:
    root = str(tree)
    return sorted(
        Path(path)
        for path in glob.glob(str(Path(root) / pattern), recursive=True)
        if Path(path).is_file()
    )


def check(packages: Path, pkg: str, ver: str, tree: Path) -> list[str]:
    """Reasons this tree may not claim coverage beyond its variants; empty means fine."""
    try:
        target = rl.find_target(packages, pkg, ver)
    except rl.RecipeError as exc:
        return [str(exc)]
    stat = rl.load_stat(target)

    declared = rl.variants_of(stat)
    covered = rl.covers_of(stat)
    extra = [abi for abi in covered if abi not in declared]
    if not extra:
        return []

    problems: list[str] = []
    payloads: list[str] = []
    for variant in declared:
        pattern = rl.artifact_glob(stat, variant)
        if not pattern:
            continue
        found = matches(tree, pattern)
        if not found:
            problems.append(
                f"{pkg}@{ver}: nothing matches '{pattern}' ({variant}) - cannot prove "
                f"the {extra} coverage claim, so the claim cannot ship"
            )
            continue
        checked = 0
        for path in found:
            # The artifact set is a *package*, not a list of binaries: it legitimately
            # carries metadata (codex-package.json) and, in later phases, data files.
            # Only ELF files make a claim about a loader, so only ELF files are judged -
            # but at least one must be there, or there is nothing to prove.
            if not _is_elf(path):
                continue
            checked += 1
            reason = elf_is_static(path)
            if reason is not None:
                problems.append(
                    f"{pkg}@{ver}: {path.relative_to(tree)} is not static ({reason}); "
                    f"covers {covered} would claim it runs on {extra} as well, "
                    f"but only {declared} has that loader"
                )
        if checked and not problems:
            payloads.append(f"{checked} ELF file(s) in {variant}")
    if not problems:
        if not payloads:
            return [
                f"{pkg}@{ver}: no ELF file in the artifact set - there is nothing to base "
                f"the {extra} coverage claim on"
            ]
        print(
            f"  {pkg}@{ver}: {', '.join(payloads)} verified static, "
            f"{extra} coverage holds"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pkg", required=True, help="package name, e.g. @scope/name")
    parser.add_argument("--ver", required=True, help="version directory name")
    parser.add_argument("--tree", default="src", help="tree holding the artifacts (default: src)")
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    args = parser.parse_args(argv)

    root = Path(args.root)
    tree = Path(args.tree)
    if not tree.is_dir():
        print(f"error: the artifact tree is missing ({tree})", file=sys.stderr)
        return 2

    problems = check(root / PACKAGES_DIR, args.pkg, args.ver, tree)
    if problems:
        print(f"{args.pkg}@{args.ver}: the coverage claim is not backed by the bytes", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"{args.pkg}@{args.ver}: coverage claim verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
