#!/usr/bin/env python3
"""Find registry entries that cannot be installed, and say which ones.

A registry can serve a *stripped* tarball under a correct name and version: the
metadata is there, the version resolves, the download succeeds, and the package then
fails at run time on a file that is simply not inside it. Measured on 2026-12-03
against the npm group repository: ``yargs@17.7.3`` arrived as 62 entries without
``build/index.cjs`` (upstream has 63), and ``esbuild@0.28.1`` arrived as three files
(``package.json``, ``LICENSE.md``, ``README.md``) instead of seven, without ``lib/``,
``install.js`` or ``bin/``. Both broke a test step with a module-resolution error that
names a file, not the registry - ``npm test`` died in mocha's CLI dependency, and
vitest died resolving ``esbuild/lib/main.js`` through vite.

The fingerprint those two share is that the registry's metadata for them carries **no**
``dist.integrity`` (and no ``dist.size``), while every intact version of the same
packages carries an integrity that matches the baseline. That is the check this tool
does: it does not guess from sizes, it asks which versions the registry serves without
an integrity at all, then optionally downloads them and compares the file lists against
the baseline registry.

Usage::

    check_registry_holes.py --package yargs --package esbuild
    check_registry_holes.py --package esbuild --verify      # download and compare too
    check_registry_holes.py --package esbuild --json

``--registry`` and ``--baseline`` default to what ``mirrors.yml`` wires (the group and
npmjs), so the common case needs no addresses. Exit status is 1 when anything suspect
or mismatched is found, which makes it usable as a gate in a drill.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mirrors as mo  # noqa: E402

#: Seconds before a registry that does not answer is reported as unreachable instead of
#: hanging the drill. The metadata documents are large (esbuild has ~480 versions).
DEFAULT_TIMEOUT = 60


@dataclass(frozen=True)
class Hole:
    """A version the registry serves without an integrity, and what the baseline says."""

    package: str
    version: str
    size: object
    baseline_integrity: str | None

    @property
    def inherited_integrity(self) -> bool:
        """Does the baseline carry an integrity the registry dropped?"""
        return self.baseline_integrity is not None

    def as_dict(self) -> dict:
        return {
            "package": self.package,
            "version": self.version,
            "size": self.size,
            "baseline_integrity": self.baseline_integrity,
        }

    def line(self) -> str:
        detail = "the baseline has an integrity, the registry dropped it" if self.inherited_integrity else "no baseline integrity either"
        return f"{self.package}@{self.version}: no dist.integrity ({detail})"


@dataclass(frozen=True)
class TagHole:
    """A dist-tag that points at a version the registry serves without an integrity.

    This is the finding that *explains* an install: npm picks a version by its
    ``dist-tags`` shortcut before it ever sorts versions (npm-pick-manifest returns
    ``versions[distTags.latest]`` when that version satisfies the requested range), so a
    ``latest`` that points at a repacked copy makes every range-based install land on the
    broken tarball - even when the intact version is right there in the same document.
    Measured 2026-12-03: the group's ``esbuild`` latest was 0.28.1 (a three-file tarball)
    while npmjs said 0.28.2, and ``yargs`` latest was 17.7.3 (no ``build/index.cjs``)
    while npmjs said 18.2.0.
    """

    package: str
    tag: str
    version: str

    def as_dict(self) -> dict:
        return {"package": self.package, "tag": self.tag, "version": self.version}

    def line(self) -> str:
        return f"{self.package} dist-tag {self.tag} -> {self.version} (no dist.integrity, so range installs land here)"


@dataclass(frozen=True)
class Findings:
    """Everything found for one package."""

    holes: tuple["Hole", ...] = ()
    mismatches: tuple["Mismatch", ...] = ()
    tags: tuple["TagHole", ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.holes or self.mismatches or self.tags)


@dataclass(frozen=True)
class Mismatch:
    """A suspect version whose tarball really does differ from the baseline."""

    package: str
    version: str
    registry_files: int
    baseline_files: int
    missing: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "package": self.package,
            "version": self.version,
            "registry_files": self.registry_files,
            "baseline_files": self.baseline_files,
            "missing": list(self.missing),
        }

    def line(self) -> str:
        missing = ", ".join(self.missing[:6]) or "(no file list difference)"
        return (
            f"{self.package}@{self.version}: {self.registry_files} files served, "
            f"{self.baseline_files} at the baseline; missing {missing}"
        )


def versions_without_integrity(metadata: dict) -> list[tuple[str, object]]:
    """``(version, dist.size)`` for every version whose dist carries no integrity.

    A version that is not published at all in this metadata is not a hole: the
    registry simply does not serve it and npm would fail loudly rather than quietly.
    """
    holes: list[tuple[str, object]] = []
    for version, document in (metadata.get("versions") or {}).items():
        dist = document.get("dist")
        if not isinstance(dist, dict):
            continue
        if not dist.get("integrity"):
            holes.append((version, dist.get("size")))
    return holes


def suspect_tags(metadata: dict) -> list[TagHole]:
    """``dist-tags`` entries whose target version is served without an integrity."""
    holes = {version for version, _ in versions_without_integrity(metadata)}
    tags = metadata.get("dist-tags") or {}
    name = metadata.get("name") or ""
    found: list[TagHole] = []
    for tag, version in tags.items():
        if version in holes:
            found.append(TagHole(name, tag, version))
    return found


def baseline_integrity(metadata: dict, version: str) -> str | None:
    document = (metadata.get("versions") or {}).get(version) or {}
    dist = document.get("dist") or {}
    return dist.get("integrity") or None


def tarball_url(metadata: dict, version: str, base: str) -> str | None:
    document = (metadata.get("versions") or {}).get(version) or {}
    dist = document.get("dist") or {}
    url = dist.get("tarball")
    if not url:
        return None
    return url


def list_files(payload: bytes) -> list[str]:
    """Every file entry of a gzipped tarball, as ``package/<name>`` paths."""
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as archive:
        return sorted(member.name for member in archive.getmembers() if member.isfile())


def compare_file_lists(served: Iterable[str], baseline: Iterable[str]) -> tuple[str, ...]:
    """Files the baseline ships that the served tarball does not."""
    served_set = set(served)
    return tuple(sorted(name for name in set(baseline) if name not in served_set))


def digest(payload: bytes) -> str:
    """A sha256 in ``hex`` - enough to tell two tarballs apart in a report."""
    return hashlib.sha256(payload).hexdigest()


def fetch(url: str, timeout: int = DEFAULT_TIMEOUT) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read()


def fetch_metadata(base: str, package: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    return json.loads(fetch(f"{base.rstrip('/')}/{package}", timeout=timeout))


def package_url_alive(url: str) -> bool:
    """Whether the address answers at all - used to report an unreachable registry."""
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            response.read(1)
        return response.status < 400 or response.status == 501
    except (urllib.error.URLError, OSError):
        return False


def check_package(
    package: str,
    registry: str,
    baseline: str,
    verify: bool,
    timeout: int = DEFAULT_TIMEOUT,
) -> Findings:
    holes: list[Hole] = []
    mismatches: list[Mismatch] = []
    tags: list[TagHole] = []
    grouped = fetch_metadata(registry, package, timeout=timeout)
    upstream = fetch_metadata(baseline, package, timeout=timeout)
    for tag in suspect_tags(grouped):
        tags.append(TagHole(package, tag.tag, tag.version))
    for version, size in versions_without_integrity(grouped):
        holes.append(Hole(package, version, size, baseline_integrity(upstream, version)))
        if not verify:
            continue
        served_url = tarball_url(grouped, version, registry)
        baseline_url = tarball_url(upstream, version, baseline)
        if not served_url or not baseline_url:
            continue
        served = list_files(fetch(served_url, timeout=timeout))
        truth = list_files(fetch(baseline_url, timeout=timeout))
        missing = compare_file_lists(served, truth)
        if missing:
            mismatches.append(Mismatch(package, version, len(served), len(truth), missing))
    return Findings(tuple(holes), tuple(mismatches), tuple(tags))


def resolved_addresses(args: argparse.Namespace, config: mo.MirrorConfig) -> tuple[str, str]:
    """``(registry, baseline)`` from the command line, else from mirrors.yml."""
    registry = args.registry or config.npm.dependencies
    baseline = args.baseline or config.npm.baseline
    return registry.rstrip("/"), baseline.rstrip("/")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", help="registry to inspect (default: mirrors.yml dependencies)")
    parser.add_argument("--baseline", help="registry of the intact tarballs (default: mirrors.yml baseline)")
    parser.add_argument(
        "--package",
        action="append",
        default=None,
        metavar="NAME",
        help="package to inspect; repeat for each one (at least one is required)",
    )
    parser.add_argument("--verify", action="store_true", help="download suspect versions and compare their file lists")
    parser.add_argument("--json", action="store_true", help="print the findings as JSON")
    parser.add_argument("--quiet", action="store_true", help="only print the problems and the summary")
    parser.add_argument("--root", default=".", help="repository root, for mirrors.yml")
    args = parser.parse_args(argv)

    if not args.package:
        parser.error("--package is required; this tool never guesses which packages matter")

    config = mo.load(Path(args.root))
    registry, baseline = resolved_addresses(args, config)

    holes: list[Hole] = []
    mismatches: list[Mismatch] = []
    tags: list[TagHole] = []
    unreachable = False
    for package in args.package:
        try:
            findings = check_package(package, registry, baseline, verify=args.verify)
        except (urllib.error.URLError, OSError, json.JSONDecodeError, tarfile.TarError) as error:
            print(f"{package}: could not be inspected ({error})", file=sys.stderr)
            unreachable = True
            continue
        holes.extend(findings.holes)
        mismatches.extend(findings.mismatches)
        tags.extend(findings.tags)

    if args.json:
        print(
            json.dumps(
                {
                    "registry": registry,
                    "baseline": baseline,
                    "holes": [hole.as_dict() for hole in holes],
                    "mismatches": [mismatch.as_dict() for mismatch in mismatches],
                    "tags": [tag.as_dict() for tag in tags],
                    "unreachable": unreachable,
                },
                indent=2,
            )
        )
    else:
        if not args.quiet:
            print(f"registry: {registry}")
            print(f"baseline: {baseline}")
            print(f"packages: {', '.join(args.package)}")
        for tag in tags:
            print(f"  [tag]     {tag.line()}")
        for hole in holes:
            print(f"  [suspect] {hole.line()}")
        for mismatch in mismatches:
            print(f"  [broken]  {mismatch.line()}")
        print(
            f"checked {len(args.package)} package(s): "
            f"{len(holes)} version(s) without an integrity, "
            f"{len(tags)} dist-tag(s) pointing at one, "
            f"{len(mismatches)} with a different file list"
            + (", and at least one package could not be read" if unreachable else "")
        )
        if holes or mismatches:
            print(
                "these versions are what a recipe install break looks like from the registry side: "
                "the names and versions are correct, the contents are not. Repair or remove them in the "
                "registry so the proxy serves the upstream tarball again - the recipe pins in "
                "packages/*/commands/build and packages/rolldown/*/tests exist only until that is done."
            )

    return 1 if (holes or mismatches or tags or unreachable) else 0


if __name__ == "__main__":
    sys.exit(main())
