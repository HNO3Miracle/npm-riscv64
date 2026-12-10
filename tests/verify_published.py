#!/usr/bin/env python3
"""Delivered-artifact check: compare what a registry serves with upstream.

The recipes in this repository promise "upstream's package plus the riscv64
increment, nothing else". That is a byte comparison, not an eyeball, so this script
compares the published tarball with the upstream one file by file. It needs a
registry that actually holds the version and a network to reach npmjs.org, which
is why it is not part of the unit suite.

Two package shapes exist (.dsh/plan.md D33):

* ``prebuild`` - upstream's package plus one directory, ``prebuilds/linux-riscv64``;
* ``wrapper`` - upstream's package where the only change is one more entry in
  ``optionalDependencies`` (rolldown-style: the binary ships as its own package);
* ``platform`` - a package that *is* upstream's platform package for another
  architecture (``--base`` points at, say, the linux-x64 tarball): same files, same
  manifest fields, only the arch-specific ones differ.

Usage::

    python3 tests/verify_published.py bufferutil 4.2.0
    python3 tests/verify_published.py rolldown 1.3.3 --shape wrapper \\
        --bindings @rolldown/binding-linux-riscv64-gnu
    python3 tests/verify_published.py ... --registry http://127.0.0.1:4873
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tarfile
import urllib.request

DEFAULT_REGISTRY = "http://127.0.0.1:4890"


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def members(raw: bytes) -> dict[str, bytes]:
    """Files of an npm tarball, keyed without the leading ``package/``."""
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        for info in tar.getmembers():
            if info.isfile():
                name = info.name.split("package/", 1)[-1]
                out[name] = tar.extractfile(info).read()
    return out


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def elf_machine(data: bytes) -> int | None:
    if data[:4] != b"\x7fELF":
        return None
    return int.from_bytes(data[18:20], "little")


def compare(ours: dict[str, bytes], base: dict[str, bytes], shape: str,
            bindings: list[str], arch: dict[str, str | None] | None = None,
            allowed_changed: list[str] | None = None
            ) -> tuple[list[str], list[str], list[str]]:
    """Return (added, removed, problems) for the shape the recipe publishes."""
    arch = arch or {}
    cpu, os_name, libc = arch.get("cpu"), arch.get("os"), arch.get("libc")
    added = sorted(set(ours) - set(base))
    removed = sorted(set(base) - set(ours))
    changed = sorted(p for p in (set(base) & set(ours)) if digest(base[p]) != digest(ours[p]))
    # A recipe may declare files it deliberately rewrites (the launcher patch a
    # same-version republish needs, CX3). They stay listed in `changed` - naming them is
    # the review - and only the *undeclared* ones are a failure.
    allowed_changed = allowed_changed or []
    problems: list[str] = []
    if shape in ("platform", "payload"):
        # `payload` is the same package shape with a different payload kind: upstream's
        # platform package for codex is a native executable tree under vendor/<triple>,
        # not a Node addon, so there is no `main` to point at and the reference tarball
        # is read for its *manifest fields*, not for a file list - the file list is what
        # the recipe's artifacts glob decides (Phase A ships fewer files than upstream's
        # x64 payload on purpose: voice and code-mode-host come later, CX5).
        payload = shape == "payload"
        # Upstream's platform tarball for another CPU is the reference. The layout has
        # to be the same once the architecture-specific binary name is normalized
        # (<something>.node), and the manifest may differ only where the architecture
        # differs.
        def layout(paths: set[str]) -> set[str]:
            return {p if not p.endswith(".node") else "<binary>.node" for p in paths}

        if payload:
            # One triple directory, nothing outside `vendor/` and the manifest: that is
            # the whole shape a launcher reads.
            triples = {path.split("/")[1] for path in ours if path.startswith("vendor/")}
            strays = [
                path for path in ours
                if path != "package.json" and not path.startswith("vendor/")
            ]
            if len(triples) != 1:
                problems.append(f"the payload has {len(triples)} triple directories: {sorted(triples)}")
            if strays:
                problems.append(f"files outside vendor/ and package.json: {strays}")
            for path, blob in sorted(ours.items()):
                if path.endswith(".json") or path == "package.json":
                    continue
                machine = elf_machine(blob)
                if machine != 243:
                    problems.append(f"{path} is not a RISC-V ELF (e_machine={machine})")
        elif layout(set(ours)) != layout(set(base)):
            problems.append(
                "layout differs from the reference: "
                f"{sorted(layout(set(ours)))} vs {sorted(layout(set(base)))}"
            )
        ours_manifest = json.loads(ours.get("package.json", b"{}"))
        base_manifest = json.loads(base.get("package.json", b"{}"))
        for field in ("description", "keywords", "homepage", "license", "engines",
                      "repository", "bugs"):
            if ours_manifest.get(field) != base_manifest.get(field):
                problems.append(
                    f"manifest field '{field}' differs from the reference: "
                    f"{ours_manifest.get(field)!r} vs {base_manifest.get(field)!r}"
                )
        for field, wanted in (("cpu", cpu), ("os", os_name), ("libc", libc)):
            if wanted is not None and ours_manifest.get(field) != [wanted]:
                problems.append(f"manifest {field} is {ours_manifest.get(field)!r}, expected [{wanted!r}]")
        # "files" names the binary itself, so it differs by construction: normalize the
        # architecture-specific part before comparing.
        def normalized_files(manifest: dict) -> list[str]:
            return ["<binary>.node" if str(item).endswith(".node") else item
                    for item in (manifest.get("files") or [])]

        if normalized_files(ours_manifest) != normalized_files(base_manifest):
            problems.append(
                f"manifest files is {ours_manifest.get('files')!r}, "
                f"the reference has {base_manifest.get('files')!r}"
            )
        if (ours_manifest.get("publishConfig") or {}).get("access") != "public":
            problems.append("manifest publishConfig.access is not public (a scoped package needs it)")
        if payload:
            if ours_manifest.get("main") is not None:
                problems.append(
                    f"manifest main is {ours_manifest.get('main')!r}; a native payload has "
                    f"no JS entrypoint - the launcher finds bin/<triple> itself"
                )
        elif not str(ours_manifest.get("main", "")).endswith(".node"):
            problems.append(f"manifest main is {ours_manifest.get('main')!r}, expected a .node file")
    elif shape == "prebuild":
        if removed:
            problems.append(f"upstream files missing from the published package: {removed}")
        unexpected = [p for p in changed if p != "package.json" and p not in allowed_changed]
        if unexpected:
            problems.append(f"files changed beyond the manifest: {unexpected}")
    else:
        if added:
            problems.append(f"the wrapper gained files: {added}")
        if removed:
            problems.append(f"upstream files missing from the published package: {removed}")
        unexpected = [p for p in changed if p != "package.json" and p not in allowed_changed]
        if unexpected:
            problems.append(f"files changed beyond the manifest: {unexpected}")
        upstream_manifest = json.loads(base.get("package.json", b"{}"))
        manifest = json.loads(ours.get("package.json", b"{}"))
        before = set((upstream_manifest.get("optionalDependencies") or {}))
        after = set((manifest.get("optionalDependencies") or {}))
        expected_after = before | set(bindings)
        if after != expected_after:
            problems.append(
                f"optionalDependencies are {sorted(after)}, expected upstream's "
                f"{len(before)} plus {bindings}"
            )
        # A recipe may drop the pack-time lifecycle scripts (prepare, prepack, postpack):
        # npm < 11 runs them on pack/publish of a directory despite --ignore-scripts,
        # and they are build-from-source steps upstream already ran. Nothing else may go.
        pack_time = ("prepare", "prepack", "postpack")

        def comparable(field: str, value):
            if field == "scripts" and isinstance(value, dict):
                value = {k: v for k, v in value.items() if k not in pack_time} or None
            return value

        for field in ("main", "files", "engines", "scripts", "dependencies", "bin", "exports"):
            if comparable(field, upstream_manifest.get(field)) != comparable(field, manifest.get(field)):
                problems.append(f"upstream field '{field}' did not survive")
    return added, removed, problems


def check_identity(ours: dict[str, bytes], name: str, version: str) -> list[str]:
    manifest = json.loads(ours.get("package.json", b"{}"))
    if manifest.get("name") != name:
        return [f"the published manifest is named {manifest.get('name')}, expected {name}"]
    if str(manifest.get("version")) != version:
        return [f"the published manifest has version {manifest.get('version')}, expected {version}"]
    return []


def check_prebuild(ours: dict[str, bytes], name: str, path: str | None = None) -> list[str]:
    path = path or f"prebuilds/linux-riscv64/{name}.node"
    node = ours.get(path, b"")
    machine = elf_machine(node)
    if machine is None:
        return [f"{path} is not an ELF"]
    if machine != 243:  # EM_RISCV
        return [f"{path} is an ELF for machine {machine}, not RISC-V (243)"]
    print(f"  riscv64 ELF: {path} ({len(node)} bytes, e_machine=243)")
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="package name as published")
    parser.add_argument("version", help="version as published")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument(
        "--changed",
        action="append",
        default=[],
        metavar="PATH",
        help="a file the recipe deliberately rewrites (repeatable), e.g. the launcher a "
        "same-version republish patches; it is still reported, just not a failure",
    )
    parser.add_argument("--base", default=None, help="upstream tarball URL (default: npmjs)")
    parser.add_argument(
        "--shape",
        choices=("prebuild", "wrapper", "platform", "payload"),
        default="prebuild",
    )
    parser.add_argument("--cpu", default=None, help="expected manifest cpu (platform shape)")
    parser.add_argument("--os", default=None, help="expected manifest os (platform shape)")
    parser.add_argument("--libc", default=None, help="expected manifest libc (platform shape)")
    parser.add_argument(
        "--bindings",
        action="append",
        default=None,
        help="platform package the wrapper added to optionalDependencies (repeatable)",
    )
    args = parser.parse_args(argv)

    bindings = args.bindings or []
    if args.shape == "wrapper" and not bindings:
        parser.error("--shape wrapper needs at least one --bindings entry")

    # The tarball's *file* name drops the scope: a scoped package lives at
    # <registry>/@scope/name/-/name-<version>.tgz, not .../-/@scope/name-<version>.tgz.
    # That is the URL shape npm itself uses, so a scoped name needs no special case here
    # beyond taking the last path segment for the file name.
    file_stem = args.name.rsplit("/", 1)[-1]
    base_url = (
        args.base
        or f"https://registry.npmjs.org/{args.name}/-/{file_stem}-{args.version}.tgz"
    )
    ours_url = f"{args.registry.rstrip('/')}/{args.name}/-/{file_stem}-{args.version}.tgz"
    ours = members(download(ours_url))
    base = members(download(base_url))

    manifest = json.loads(ours.get("package.json", b"{}"))
    arch = {"cpu": args.cpu, "os": args.os, "libc": args.libc}
    added, removed, problems = compare(ours, base, args.shape, bindings, arch, args.changed)
    problems += check_identity(ours, args.name, args.version)

    print(f"=== {args.name}@{args.version} ({args.shape})")
    print(f"  upstream: {len(base)} files, published: {len(ours)} files")
    print(f"  added  : {added}")
    print(f"  changed: {[p for p in (set(base) & set(ours)) if digest(base[p]) != digest(ours[p])]}")
    print(f"  removed: {removed}")
    print(f"  manifest: name/version {manifest.get('name')}@{manifest.get('version')}, "
          f"main {manifest.get('main')}, cpu {manifest.get('cpu')}, "
          f"os {manifest.get('os')}, libc {manifest.get('libc')}")
    print(f"  publishConfig: {manifest.get('publishConfig')}")

    if args.shape == "prebuild":
        expected = [f"prebuilds/linux-riscv64/{args.name}.node"]
        if added != expected:
            problems.append(f"added files are {added}, expected exactly {expected}")
        problems += check_prebuild(ours, args.name)
    elif args.shape == "payload":
        # Nothing extra to add: the ELF and layout checks for this shape live in compare()
        # (they need every file, not just one binary named by main). Say what was found.
        triples = {path.split("/")[1] for path in ours if path.startswith("vendor/")}
        for triple in sorted(triples):
            binaries = sorted(
                path for path in ours
                if path.startswith(f"vendor/{triple}/") and not path.endswith(".json")
            )
            print(f"  payload: {triple} ({len(binaries)} file(s): {', '.join(binaries)})")
    elif args.shape == "platform":
        # A platform package keeps its binary at the root of the tarball, under the
        # name its manifest.main names.
        problems += check_prebuild(ours, args.name, str(manifest.get("main") or ""))
        readme = ours.get("README.md", b"").decode("utf-8", "replace").strip()
        if readme:
            print(f"  README: {readme.splitlines()[-1]}")

    for problem in problems:
        print(f"  [FAIL] {problem}")
    if not problems:
        print("  [ok] the published package is upstream plus the riscv64 increment")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
