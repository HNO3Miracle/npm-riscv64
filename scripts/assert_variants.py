#!/usr/bin/env python3
"""Assert the assembled tree really holds one artifact per declared ABI.

The publish job builds its tree from every variant's build tree (D43/A1). Those arrive
as separate artifacts, produced by separate jobs, and a job that fails halfway leaves the
rest intact - so "the tarball says it supports glibc and musl" has to be checked against
what is actually in the tree, not against what the matrix intended.

An empty glob is the failure this catches: it is green everywhere else. A package
published with one prebuild while `.stat` promises two is the silent half-support the
whole design exists to prevent, and a consumer on the other libc would find out.

Usage::

    assert_variants.py --pkg bufferutil --ver 4.2.0 --tree src --variants glibc musl
"""

from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recipe_lib as rl  # noqa: E402

#: Where recipes live, relative to the repository root.
PACKAGES_DIR = "packages"


def matches(tree: Path, pattern: str) -> list[str]:
    """Files in ``tree`` matching a recipe glob (relative, ``*``/``**`` aware)."""
    root = str(tree)
    found = glob.glob(str(Path(root) / pattern), recursive=True)
    return sorted(path for path in found if Path(path).is_file())


def check(
    packages: Path, pkg: str, ver: str, tree: Path, variants: list[str]
) -> list[str]:
    """Return the reasons this tree is not publishable; empty means it is."""
    try:
        target = rl.find_target(packages, pkg, ver)
    except rl.RecipeError as exc:
        return [str(exc)]
    stat = rl.load_stat(target)

    declared = rl.variants_of(stat)
    problems: list[str] = []

    unexpected = [variant for variant in variants if variant not in declared]
    if unexpected:
        problems.append(
            f"{pkg}@{ver} was built for {unexpected}, which it does not declare "
            f"(declared: {declared}) - the tree and the recipe disagree"
        )
    missing_jobs = [variant for variant in declared if variant not in variants]
    if missing_jobs:
        problems.append(
            f"{pkg}@{ver} declares {missing_jobs} but no build tree for it arrived: "
            "publishing now would ship a package that is missing part of its support"
        )

    for variant in declared:
        if variant not in variants:
            continue
        pattern = rl.artifact_glob(stat, variant)
        if not pattern:
            problems.append(f"{pkg}@{ver}: no artifacts glob for {variant}")
            continue
        found = matches(tree, pattern)
        if not found:
            problems.append(
                f"{pkg}@{ver}: nothing in the tree matches '{pattern}' ({variant}) - "
                "the job would have been green and shipped nothing"
            )
        else:
            print(f"  {variant}: {pattern} -> {len(found)} file(s), e.g. {Path(found[0]).name}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pkg", required=True, help="package name, e.g. @scope/name")
    parser.add_argument("--ver", required=True, help="version directory name")
    parser.add_argument("--tree", default="src", help="assembled source tree (default: src)")
    parser.add_argument(
        "--variants",
        nargs="+",
        required=True,
        help="ABIs whose build trees were collected, in declared order",
    )
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    args = parser.parse_args(argv)

    root = Path(args.root)
    tree = Path(args.tree)
    if not tree.is_dir():
        print(f"error: the assembled tree is missing ({tree})", file=sys.stderr)
        return 2

    problems = check(root / PACKAGES_DIR, args.pkg, args.ver, tree, args.variants)
    if problems:
        print(f"{args.pkg}@{args.ver}: the assembled tree is not publishable", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"{args.pkg}@{args.ver}: every declared ABI is present, publishing is safe")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
