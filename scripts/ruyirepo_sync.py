#!/usr/bin/env python3
"""Builds the npm support list that the homepage and ruyirepo publish.

Two repositories need the same facts in two shapes:

* ``RuyiRepo/RuyiRepo.github.io`` reads ``src/data/npm.json`` - an object the site
  renders as a table of supported packages;
* ``RuyiRepo/ruyirepo`` reads ``data/npm.md`` - the same table as markdown, next to
  ``data/pypi.md``.

Both are generated here from ``packages/**`` of this repository, because that is the
only place where a riscv64 build of an npm package is declared (``.stat`` says which
name and version are published, which upstream tarball is the baseline, and which
patches are the riscv64 increment; see docs/recipe-spec.md).

Decisions this file implements (.dsh/主页与主仓同步计划-2026-11-27.md, A1-A14):

* ``noarch`` is the key for packages that need no riscv64 build (not pypi's ``any``);
* ``updated_at`` is the job's own run time, written as a *string* of epoch seconds so
  both files parse the same way, and it advances on every run - the daily PR is the
  site's liveness signal, not a side effect of the payload changing;
* one row per version, because ``base`` and ``patch`` are per-version; ``arch`` is a
  *list* - one version can ship a glibc build and a musl build (D43/A17) - and a
  single ABI is still a list, so the column keeps one shape;
* a missing patch is written as ``-`` in both files, so the page can print it as is;
* ``base`` is the *upstream baseline* tarball, and for a package split into a wrapper
  plus per-platform bindings (rolldown) it is the *wrapper's* baseline - the bindings
  have no upstream tarball at all (their npm tarballs are 404);
* every version is checked against the read registry: a version the group repository
  does not serve is dropped and named, while a failed *lookup* only marks the entry
  unchecked - a flaky registry must not silently delete rows.

Usage::

    ruyirepo_sync.py --out-dir .sync-out                     # generate
    ruyirepo_sync.py --out-dir .sync-out \
        --existing-json /tmp/target/src/data/npm.json \
        --existing-md /tmp/target/data/npm.md               # ... and compare
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recipe_lib as rl  # noqa: E402

#: Keys of ``supportedSoftware``. ``noarch`` is this project's spelling; pypi.json
#: uses ``any`` for the same idea and the plan records why the two differ (A1).
RISCV_KEY = "riscv64"
NOARCH_KEY = "noarch"

#: A recipe's consumer-facing package is the ``role: main`` publish target; platform
#: packages (``@rolldown/binding-linux-riscv64-gnu``) are pulled in by the wrapper.
MAIN_ROLE = "main"

#: The ABI a recipe targets when it declares riscv64 without saying which libc.
DEFAULT_LIBC = "glibc"

#: What both files write when a recipe carries no upstream increment (A8).
EMPTY_PATCH = "-"

#: Architectures this generator understands. Anything else is a bug in a recipe, not
#: something to invent a name for.
#: The ABIs a recipe can build for. Fixed order: glibc first, then musl, everywhere -
#: in ``arch`` lists, in the markdown table and in the diff a pull request shows.
LIBC_VALUES = ("glibc", "musl")
ARCH_VALUES = tuple(f"riscv64_{libc}" for libc in LIBC_VALUES)

#: npm's own URL convention for a package tarball. Used only when a recipe's ``.stat``
#: does not declare ``base`` (rolldown's wrapper does not).
NPM_BASE = "https://registry.npmjs.org"

#: The read registry consumers actually install from (D41). An open group repository:
#: anonymous reads, so the daily job needs no credential.
DEFAULT_REGISTRY = "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-group"

#: Hosts the generated links may point at. A wider list is a mistake, not a feature.
URL_HOSTS = ("registry.npmjs.org", "raw.githubusercontent.com")

#: The footer's timezone: the site says "last updated" in the readers' timezone.
TZ_UTC8 = timezone(timedelta(hours=8))

#: The footer line starts with this, and everything after it is regenerated per run.
FOOTER_PREFIX = "Last updated:"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _version_chunks(text: str) -> tuple:
    out: list[tuple[int, object]] = []
    for part in re.split(r"[.+-]", text):
        if part.isdigit():
            out.append((0, int(part)))
        elif part:
            out.append((1, part))
    return tuple(out)


def version_key(version: str) -> tuple:
    """Sort versions numerically, with prereleases before their release.

    ``1.2.3-beta.1`` sorts before ``1.2.3``, which sorts before ``1.2.10``. Version
    directories are not required to be semver (a recipe may pin a git ref), so the
    fallback is plain text inside the chunk comparison rather than an error.
    """
    core, sep, rest = version.partition("-")
    return (_version_chunks(core), 0 if sep else 1, _version_chunks(rest))


def name_key(name: str) -> tuple:
    return (name.lower(), name)


def riscv64_arches(stat: dict) -> list[str] | None:
    """Which riscv64 ABIs a recipe ships, as ``arch`` values, or ``None`` for no build.

    One version can produce more than one binary now: the same recipe builds against
    glibc and against musl, and both ship from the same version directory (.dsh/plan.md
    D43). So ``arch`` is a list, in a fixed order - glibc first, then musl - because the
    file it lands in is compared byte for byte every day and an accidental order flip
    would open a pull request for nothing.

    Three declarations count, in order:

    1. ``variants:`` in ``.stat`` - the recipe says which ABIs it builds, which is the
       only source that survives a group-specific naming scheme;
    2. a publish target that states ``libc`` (a platform package such as rolldown's
       binding, or a wrapper's optional dependencies on one);
    3. a libc tag in the file names the recipe stages or overlays - node-gyp-build
       expresses libc as ``pkg.glibc.node`` / ``pkg.musl.node`` inside one directory,
       never as a directory suffix, so the *path* alone cannot carry it (measured
       2026-12-02: a ``linux-riscv64-musl/`` directory is ignored by that loader).
    """
    publish = [e for e in (stat.get("npm_publish") or []) if isinstance(e, dict)]
    libcs: set[str] = set()

    # ``covers`` first: it is the ABI list a *consumer* cares about ("install it here"),
    # and it defaults to ``variants`` so nothing changes for recipes that do not declare
    # it. One static build can cover two libcs, and then the homepage should say so
    # (CX9) - the alternative labels a package as installable nowhere but musl while it
    # demonstrably runs on glibc too.
    covered = stat.get("covers")
    if isinstance(covered, (list, tuple)) and covered:
        libcs.update(str(v).strip().lower() for v in covered if str(v).strip())
        known = [f"riscv64_{libc}" for libc in LIBC_VALUES if libc in libcs]
        unknown = [f"riscv64_{libc}" for libc in sorted(libcs) if libc not in LIBC_VALUES]
        return known + unknown

    declared = stat.get("variants")
    if isinstance(declared, (list, tuple)) and declared:
        libcs.update(str(v).strip().lower() for v in declared if str(v).strip())

    for entry in publish:
        if str(entry.get("cpu") or "").strip().lower() == "riscv64":
            libcs.add(str(entry.get("libc") or DEFAULT_LIBC).strip().lower())

    for entry in publish:
        for dep in entry.get("optional_dependencies") or []:
            dep_name = str(dep).lower()
            if "riscv64" in dep_name and ("binding" in dep_name or "prebuild" in dep_name):
                libcs.add("musl" if "-musl" in dep_name else "glibc")

    # A file-name tag is the only libc signal some recipes carry: node-gyp-build reads
    # ``pkg.glibc.node`` / ``pkg.musl.node`` inside one ``linux-riscv64/`` directory, and
    # napi-rs names its binary ``...riscv64-gnu.node`` / ``...riscv64-musl.node``.
    for text in _riscv64_paths(stat):
        if ".musl." in text or "-musl." in text:
            libcs.add("musl")
        if ".glibc." in text or "-gnu." in text:
            libcs.add("glibc")

    if libcs:
        # Known ABIs in the fixed order, then anything unrecognised as it was declared -
        # the document check rejects that, and naming it here makes the message useful.
        known = [f"riscv64_{libc}" for libc in LIBC_VALUES if libc in libcs]
        unknown = [f"riscv64_{libc}" for libc in sorted(libcs) if libc not in LIBC_VALUES]
        return known + unknown

    for text in _riscv64_paths(stat):
        if "riscv64" in text:
            return [f"riscv64_{DEFAULT_LIBC}"]
    return None


def _riscv64_paths(stat: dict) -> list[str]:
    """Every path-ish string a recipe declares, lowercased, for arch detection."""
    texts: list[str] = []

    artifacts = stat.get("artifacts")
    if isinstance(artifacts, dict):
        texts.extend(str(v) for k, v in artifacts.items() if k == "path")
    elif isinstance(artifacts, (str, list)):
        texts.extend([artifacts] if isinstance(artifacts, str) else [str(a) for a in artifacts])

    for entry in stat.get("npm_publish") or []:
        if not isinstance(entry, dict):
            continue
        overlay = entry.get("overlay")
        if isinstance(overlay, str):
            texts.append(overlay)
        elif isinstance(overlay, list):
            texts.extend(str(item) for item in overlay)
    return [t.lower() for t in texts if t]


def main_publish(stat: dict) -> dict | None:
    """The consumer-facing publish target, or ``None`` when the recipe has none."""
    for entry in stat.get("npm_publish") or []:
        if isinstance(entry, dict) and str(entry.get("role") or "").strip() == MAIN_ROLE:
            return entry
    return None


def tarball_url(name: str, version: str) -> str:
    """npm's own tarball URL for ``name@version``.

    A scoped name keeps the scope in the path and drops it from the file name:
    ``@scope/pkg`` - ``.../@scope/pkg/-/pkg-1.0.0.tgz``.
    """
    return f"{NPM_BASE}/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"


def base_of(stat: dict, name: str, version: str) -> tuple[str, bool]:
    """The baseline tarball and whether it had to be derived.

    ``derived`` is reported, not hidden: a synthesized URL is a convention, while a
    declared one is pinned by integrity in the recipe.
    """
    entry = main_publish(stat)
    if entry is not None:
        base = entry.get("base")
        if isinstance(base, dict):
            url = str(base.get("url") or "")
            if url:
                return url, False
    return tarball_url(name, version), True


def patch_urls(target: rl.Target, stat: dict, source_repo: str, branch: str) -> list[str]:
    """Raw links to the recipe's upstream increments, sorted, or ``[]`` when none."""
    paths = [
        str(item.get("patch"))
        for item in (stat.get("upstream_increments") or [])
        if isinstance(item, dict) and item.get("patch")
    ]
    if not paths:
        return []
    root = f"https://raw.githubusercontent.com/{source_repo}/{branch}"
    recipe = f"packages/{target.pkg}/{target.ver}"
    return [f"{root}/{recipe}/{path}" for path in sorted(paths)]


# --------------------------------------------------------------------------
# registry check
# --------------------------------------------------------------------------


class RegistryLookup:
    """Asks the read registry which versions of a package it serves.

    Three outcomes matter and they are not the same thing:

    * ``["1.0.0", ...]`` - the registry answered; the list (possibly empty) is truth;
    * ``None`` - the lookup itself failed (network, auth, npm missing), so the entry
      must be kept and marked unchecked rather than deleted;
    * ``[]`` - the registry answered that it has nothing under that name.

    A 404 from npm is the "answered, nothing there" case; every other non-zero exit
    is a failed lookup.
    """

    def __init__(
        self,
        registry: str = DEFAULT_REGISTRY,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout: int = 60,
        cache_dir: str | None = None,
    ) -> None:
        self.registry = registry
        self.run = run
        self.timeout = timeout
        self._cache: dict[str, list[str] | None] = {}
        self._cache_dir = cache_dir
        self._owns_cache_dir = False

    def versions(self, package: str) -> list[str] | None:
        if package in self._cache:
            return self._cache[package]
        result = self._query(package)
        self._cache[package] = result
        return result

    @property
    def cache_dir(self) -> str:
        """A cache directory npm can always write to.

        Without this, npm fails on a runner whose ``$HOME`` is read-only
        ("ENOENT ... mkdir '/root/.npm/_cacache'") and every lookup degrades to
        "unchecked" - a silent loss of the verification this step exists for.
        """
        if self._cache_dir is None:
            import tempfile

            self._cache_dir = tempfile.mkdtemp(prefix="ruyirepo-npm-cache-")
            self._owns_cache_dir = True
            import atexit
            import shutil

            atexit.register(shutil.rmtree, self._cache_dir, True)
        return self._cache_dir

    def _query(self, package: str) -> list[str] | None:
        argv = [
            "npm",
            "view",
            package,
            "versions",
            "--json",
            "--registry",
            self.registry,
            "--cache",
            self.cache_dir,
            "--no-audit",
            "--no-fund",
        ]
        try:
            proc = self.run(argv, capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            combined = f"{proc.stdout}\n{proc.stderr}"
            if "E404" in combined or "404" in combined:
                return []
            return None
        return _parse_versions(proc.stdout)


def _parse_versions(stdout: str) -> list[str] | None:
    text = stdout.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(data, str):
        return [data]
    if isinstance(data, list):
        return [str(item) for item in data]
    if isinstance(data, dict):
        # npm prints a single version as a bare string, a package with one version as
        # an array, and (for some registries) an object of manifests.
        return [str(k) for k in data]
    return None


class NoRegistryCheck:
    """Stand-in used by tests and by ``--no-registry-check``: never decides anything."""

    def versions(self, package: str) -> list[str] | None:  # noqa: ARG002 - interface
        return None


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------


@dataclass
class Sync:
    """Everything one run knows: the two lists plus what it had to leave out."""

    riscv64: list[dict] = field(default_factory=list)
    noarch: list[dict] = field(default_factory=list)
    derived_base: list[str] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    not_published: list[dict] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    recipes_seen: int = 0


def collect(
    packages_root: Path,
    source_repo: str,
    branch: str,
    lookup: object | None = None,
) -> Sync:
    """Walk ``packages/**`` and build both lists."""
    lookup = lookup or NoRegistryCheck()
    sync = Sync()

    for target in rl.enumerate_targets(packages_root):
        sync.recipes_seen += 1

        if (target.path / rl.DISABLE_FILE).is_file():
            sync.disabled.append(target.ident)
            continue

        try:
            stat = rl.load_stat(target)
        except rl.RecipeError as exc:
            sync.skipped.append({"recipe": target.ident, "reason": str(exc)})
            continue

        problems = rl.validate_stat(target, stat)
        if problems:
            sync.skipped.append(
                {"recipe": target.ident, "reason": "invalid recipe: " + "; ".join(problems)}
            )
            continue

        publish = main_publish(stat)
        if publish is None:
            sync.skipped.append(
                {"recipe": target.ident, "reason": "no npm_publish target with role: main"}
            )
            continue

        name = str(publish.get("name") or rl.main_publish_name(stat, target.pkg))
        version = str(publish.get("version") or target.ver)

        arches = riscv64_arches(stat)
        unknown = [a for a in (arches or []) if a not in ARCH_VALUES]
        if unknown:
            sync.skipped.append(
                {
                    "recipe": target.ident,
                    "reason": f"unknown riscv64 ABI {unknown} (expected values from {', '.join(ARCH_VALUES)})",
                }
            )
            continue

        served = lookup.versions(name)  # type: ignore[attr-defined]
        if served is None:
            if name not in sync.unchecked:
                sync.unchecked.append(name)
        elif version not in served:
            sync.not_published.append({"name": name, "version": version})
            continue

        if arches is None:
            sync.noarch.append({"name": name, "version": version})
            continue

        base, derived = base_of(stat, name, version)
        if derived:
            sync.derived_base.append(f"{name}@{version}")

        patches = patch_urls(target, stat, source_repo, branch)
        sync.riscv64.append(
            {
                "name": name,
                "version": version,
                "arch": arches,
                "base": base,
                "patch": ", ".join(patches) if patches else EMPTY_PATCH,
            }
        )

    sync.riscv64.sort(key=lambda e: (name_key(e["name"]), version_key(e["version"])))
    sync.noarch.sort(key=lambda e: (name_key(e["name"]), version_key(e["version"])))
    return sync


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def document(sync: Sync, updated_at: int) -> dict:
    """The exact object ``npm.json`` holds, in the key order the plan fixed."""
    return {
        "updated_at": str(updated_at),
        "supportedSoftware": {
            RISCV_KEY: sync.riscv64,
            NOARCH_KEY: sync.noarch,
        },
    }


def render_json(sync: Sync, updated_at: int) -> str:
    return json.dumps(document(sync, updated_at), indent=2, ensure_ascii=False) + "\n"


def footer(updated_at: int, source_repo: str, branch: str, commit: str) -> str:
    moment = datetime.fromtimestamp(int(updated_at), TZ_UTC8)
    stamp = moment.strftime("%Y-%m-%d %H:%M")
    tail = f" ({commit})" if commit else ""
    return f"{FOOTER_PREFIX} {stamp} (UTC+8) · source: {source_repo}@{branch}{tail}"


#: Characters that would end a markdown link early. The URL part is percent-encoded
#: rather than escaped with backslashes, because a registry URL is machine-readable first
#: and a copy-paste of it has to keep working.
LINK_UNSAFE = ((" ", "%20"), ("(", "%28"), (")", "%29"), ("<", "%3C"), (">", "%3E"))


def link_cell(url: str, text: str | None = None) -> str:
    """``[text](url)`` - the cell a reader clicks.

    Why a link at all (A17): the reader of ``npm.md`` wants the tarball and the patch as
    something to click, and a raw URL makes every row impossible to scan. The label is
    the file name, which says which version and where it came from.
    """
    raw = str(url)
    label = text or raw.rstrip("/").rsplit("/", 1)[-1] or raw
    for unsafe, escape in LINK_UNSAFE:
        raw = raw.replace(unsafe, escape)
    return f"[{label}]({raw})"


def url_cell(url: str) -> str:
    """The ``base`` column: one tarball, shown by its file name."""
    return link_cell(url)


def arch_cell(arches: object) -> str:
    """The ``arch`` column: a list, spelled the way pandas prints one.

    ``['riscv64_glibc', 'riscv64_musl']`` is what a dataframe cell of lists shows, and
    matching that keeps this table readable next to ``pypi.md``. A single ABI is still a
    list - one shape for the column, so a later musl build does not change the format
    (A17).
    """
    values = [str(value) for value in (arches if isinstance(arches, list) else [arches])]
    return str(values)


def patch_cell(patch: str) -> str:
    """The ``patch`` column: one link per increment, or the ``-`` sentinel.

    Several increments share a cell and are joined with ``, `` (Q14): a second row per
    patch would break the one-row-per-version rule (A3).
    """
    parts = [part.strip() for part in str(patch).split(",") if part.strip()]
    if not parts or parts == [EMPTY_PATCH]:
        return EMPTY_PATCH
    return ", ".join(link_cell(part) for part in parts)


def _markdown_table(rows: Sequence["Column"], headers: Sequence[str]) -> list[str]:
    """A padded table, aligned on the *rendered* cell.

    A link is much wider than its label, so the column width is what the cell actually
    occupies: padding by the label alone would leave the separator row shorter than the
    rows it separates. Every cell here is already final text, so alignment in the source
    (which is what a diff shows) costs nothing.
    """
    widths = [
        max([len(head)] + [len(row[index]) for row in rows])
        for index, head in enumerate(headers)
    ]
    lines = [
        "|" + "|".join(f" {head.ljust(width)} " for head, width in zip(headers, widths)) + "|",
        "|" + "|".join(":" + "-" * (width + 1) for width in widths) + "|",
    ]
    for row in rows:
        lines.append("|" + "|".join(f" {cell.ljust(width)} " for cell, width in zip(row, widths)) + "|")
    return lines


#: ``Column`` is just a row of strings; the alias keeps signatures readable.
Column = Sequence[str]

MARKDOWN_HEADERS = ("name", "version", "arch", "base", "patch")


def render_markdown(sync: Sync, updated_at: int, source_repo: str, branch: str, commit: str) -> str:
    """The ``npm.md`` file: padded table like ``pypi.md``, plus a freshness footer.

    The footer is not decoration. The file has no timestamp field of its own, so on a
    day when no package changed it would be byte-identical and GitHub would refuse to
    open a pull request at all ("No commits between ..."). The footer carries the same
    instant as ``updated_at``, which is what makes the daily PR meaningful (A14).
    """
    rows = [
        [
            entry["name"],
            entry["version"],
            arch_cell(entry["arch"]),
            url_cell(entry["base"]),
            patch_cell(entry["patch"]),
        ]
        for entry in sync.riscv64
    ]
    lines = _markdown_table(rows, MARKDOWN_HEADERS)
    lines.append("")
    lines.append(footer(updated_at, source_repo, branch, commit))
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# the checks that guard a generated file
# --------------------------------------------------------------------------


def problems_with_document(doc: dict) -> list[str]:
    """Everything wrong with a generated ``npm.json``, as human readable lines."""
    problems: list[str] = []

    stamp = doc.get("updated_at")
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]+", stamp):
        problems.append("updated_at must be a numeric string (epoch seconds, pypi.json's shape)")

    software = doc.get("supportedSoftware")
    if not isinstance(software, dict):
        return problems + ["supportedSoftware must be a mapping"]
    if sorted(software) != sorted([RISCV_KEY, NOARCH_KEY]):
        problems.append(
            f"supportedSoftware must hold exactly {RISCV_KEY} and {NOARCH_KEY}, got {sorted(software)}"
        )

    seen: set[tuple[str, str]] = set()
    for key, entries in software.items():
        if not isinstance(entries, list):
            problems.append(f"supportedSoftware.{key} must be a list")
            continue
        for index, entry in enumerate(entries):
            where = f"supportedSoftware.{key}[{index}]"
            if not isinstance(entry, dict):
                problems.append(f"{where} must be a mapping")
                continue
            fields = (["name", "version", "arch", "base", "patch"] if key == RISCV_KEY else ["name", "version"])
            extra = sorted(set(entry) - set(fields))
            # ``patch`` is allowed to be the sentinel "-", so only its type is checked
            # here; every other field must actually carry something.
            missing = [f for f in fields if f != "patch" and not entry.get(f)]
            if extra:
                problems.append(f"{where} has unexpected keys: {extra}")
            if missing:
                problems.append(f"{where} is missing: {missing}")
            ident = (str(entry.get("name")), str(entry.get("version")))
            if ident in seen:
                problems.append(f"{where} duplicates {ident[0]}@{ident[1]}")
            seen.add(ident)
            name = ident[0]
            if name.startswith("@") and name.count("/") != 1:
                problems.append(f"{where}.name '{name}' must look like @scope/name")
            if key != RISCV_KEY:
                continue
            arch = entry.get("arch")
            if not isinstance(arch, list):
                problems.append(
                    f"{where}.arch must be a list of ABI names, got {arch!r} "
                    f"(one ABI is still a list: ['{ARCH_VALUES[0]}'])"
                )
            else:
                unknown = [value for value in arch if value not in ARCH_VALUES]
                if unknown:
                    problems.append(f"{where}.arch has unknown values: {unknown}")
                elif len(set(arch)) != len(arch):
                    problems.append(f"{where}.arch repeats {arch}")
                elif arch != [value for value in ARCH_VALUES if value in set(arch)]:
                    # Fixed order keeps the daily file stable and the diff readable.
                    problems.append(
                        f"{where}.arch '{arch}' is not in the fixed order {list(ARCH_VALUES)}"
                    )
            base = str(entry.get("base") or "")
            if not _allowed_url(base):
                problems.append(f"{where}.base is not an allowed URL: {base}")
            patch = entry.get("patch")
            if not isinstance(patch, str):
                problems.append(f"{where}.patch must be a string")
            elif patch != EMPTY_PATCH:
                for part in [p.strip() for p in patch.split(",") if p.strip()]:
                    if not _allowed_url(part):
                        problems.append(f"{where}.patch is not an allowed URL: {part}")
    return problems


def _allowed_url(url: str) -> bool:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        return False
    return parts.netloc in URL_HOSTS or parts.netloc.endswith(tuple(f".{h}" for h in URL_HOSTS))


# --------------------------------------------------------------------------
# comparing against what the target repositories already hold
# --------------------------------------------------------------------------


@dataclass
class Change:
    """What one target file would change by, and whether anything but time moved."""

    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: int = 0
    exists: bool = True
    timestamp_only: bool = False
    previous_updated_at: str | None = None

    @property
    def package_changed(self) -> bool:
        return bool(self.added or self.removed or self.updated)


def compare_json(new_text: str, existing_text: str | None) -> Change:
    change = Change()
    if existing_text is None:
        change.exists = False
        return change

    try:
        existing = json.loads(existing_text)
    except json.JSONDecodeError:
        change.exists = False
        return change
    stamp = existing.get("updated_at")
    change.previous_updated_at = str(stamp) if stamp is not None else None

    old_rows = _rows_of(existing)
    new_rows = _rows_of(json.loads(new_text))
    for ident in sorted(set(new_rows) | set(old_rows)):
        old = old_rows.get(ident)
        new = new_rows.get(ident)
        if old is None:
            change.added.append(f"{ident[0]}@{ident[1]}")
        elif new is None:
            change.removed.append(f"{ident[0]}@{ident[1]}")
        elif old != new:
            change.updated.append(f"{ident[0]}@{ident[1]}")
        else:
            change.unchanged += 1
    change.timestamp_only = not change.package_changed
    return change


def _rows_of(doc: dict) -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    software = doc.get("supportedSoftware")
    if not isinstance(software, dict):
        return rows
    for entries in software.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and entry.get("name") and entry.get("version"):
                rows[(str(entry["name"]), str(entry["version"]))] = entry
    return rows


def compare_markdown(new_text: str, existing_text: str | None) -> Change:
    change = Change()
    if existing_text is None:
        change.exists = False
        return change

    def rows(text: str) -> dict[tuple[str, str], str]:
        found: dict[tuple[str, str], str] = {}
        header_seen = False
        for line in text.splitlines():
            if not line.startswith("|"):
                continue
            if line.startswith("|:"):
                continue
            if not header_seen:
                header_seen = True
                continue
            cells = [c.strip() for c in line.split("|")[1:-1]]
            if len(cells) >= 2 and cells[0] and cells[1]:
                found[(cells[0], cells[1])] = "|".join(cells)
        return found

    old_rows = rows(existing_text)
    new_rows = rows(new_text)
    for ident in sorted(set(new_rows) | set(old_rows)):
        old = old_rows.get(ident)
        new = new_rows.get(ident)
        if old is None:
            change.added.append(f"{ident[0]}@{ident[1]}")
        elif new is None:
            change.removed.append(f"{ident[0]}@{ident[1]}")
        elif old != new:
            change.updated.append(f"{ident[0]}@{ident[1]}")
        else:
            change.unchanged += 1
    change.timestamp_only = not change.package_changed
    return change


def normalised_markdown(text: str) -> str:
    """``text`` with its footer line blanked, so only package rows are compared."""
    lines = [
        f"{FOOTER_PREFIX} <timestamp>" if line.startswith(FOOTER_PREFIX) else line
        for line in text.splitlines()
    ]
    return "\n".join(lines)


def unified_diff(old: str, new: str, path: str) -> str:
    import difflib

    diff = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=3,
    )
    return "".join(diff)


# --------------------------------------------------------------------------
# the pull request body
# --------------------------------------------------------------------------


def render_pr_body(
    sync: Sync,
    change: Change,
    target: tuple[str, str],
    stamp_text: str,
    source_repo: str,
    branch: str,
    commit: str,
    run_url: str = "",
) -> str:
    """The four sections the plan fixes for a daily PR body."""
    lines: list[str] = [
        f"## npm support list - {stamp_text}",
        "",
        f"Generated from `{source_repo}@{branch}` at `{commit or 'unknown'}`"
        + (f" in {run_url}" if run_url else "")
        + f" for `{target[0]}` / `{target[1]}`.",
        "",
    ]

    if not change.exists:
        lines.append("The file does not exist yet in this repository - this PR creates it.")
        lines.append("")
    elif change.timestamp_only:
        lines.append("**No package changes - `updated_at` only.** The list is unchanged; this PR")
        lines.append("carries today's timestamp so the published lists show a fresh update date.")
        lines.append("")
        if change.previous_updated_at:
            lines.append(f"previous timestamp: `{change.previous_updated_at}`")
            lines.append("")

    # A table with only a header is noise: when there is nothing to compare (the first
    # run) or nothing to report (a timestamp-only run), the sentence above already says
    # what happened. Print the table only when it has rows.
    rows: list[str] = []
    for label, items in (("added", change.added), ("updated", change.updated), ("removed", change.removed)):
        if items:
            rows.append(f"| {label} | {', '.join(f'`{i}`' for i in items)} |")
    if change.unchanged:
        rows.append(f"| unchanged | {change.unchanged} row(s) |")
    if rows:
        lines.append("| change | packages |")
        lines.append("|:---|:---|")
        lines.extend(rows)
        lines.append("")

    if sync.not_published:
        lines.append("### Not published yet")
        lines.append("")
        lines.append("These recipes are in `packages/` but the read registry does not serve them, so")
        lines.append("they are left out of the list:")
        lines.append("")
        for item in sync.not_published:
            lines.append(f"- `{item['name']}@{item['version']}`")
        lines.append("")

    if sync.unchecked:
        lines.append("### Registry check failed (entries kept unchecked)")
        lines.append("")
        lines.append("The read registry could not be queried for these packages, so their entries are")
        lines.append("kept as if published. This is a lookup problem, not a package problem:")
        lines.append("")
        for name in sync.unchecked:
            lines.append(f"- `{name}`")
        lines.append("")

    if sync.skipped:
        lines.append("### Recipes left out")
        lines.append("")
        for item in sync.skipped:
            lines.append(f"- `{item['recipe']}` - {item['reason']}")
        lines.append("")

    if sync.derived_base:
        lines.append("### Baseline URL derived, not declared")
        lines.append("")
        lines.append(
            "`base` is npm's own tarball URL for these because the recipe's `.stat` does not"
        )
        lines.append("declare one:")
        lines.append("")
        for ident in sync.derived_base:
            lines.append(f"- `{ident}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_summary(
    sync: Sync,
    changes: dict[str, Change],
    stamp_text: str,
    diffs: dict[str, str],
) -> str:
    """The markdown the workflow puts on the run's summary page (A15)."""
    lines = [f"## npm support list - {stamp_text}", ""]
    lines.append(f"- recipes scanned: {sync.recipes_seen}")
    lines.append(f"- riscv64 rows: {len(sync.riscv64)}")
    lines.append(f"- noarch rows: {len(sync.noarch)}")
    if sync.disabled:
        lines.append(f"- disabled recipes: {', '.join(sync.disabled)}")
    if sync.not_published:
        lines.append(f"- not published yet: {len(sync.not_published)}")
    if sync.unchecked:
        lines.append(f"- registry unchecked: {len(sync.unchecked)}")
    if sync.skipped:
        lines.append(f"- recipes left out: {len(sync.skipped)}")
    lines.append("")

    lines.append("| target | result |")
    lines.append("|:---|:---|")
    for key, change in changes.items():
        if not change.exists:
            result = "file does not exist yet"
        elif change.timestamp_only:
            result = "timestamp only"
        else:
            result = (
                f"added {len(change.added)} / updated {len(change.updated)} / "
                f"removed {len(change.removed)} / unchanged {change.unchanged}"
            )
        lines.append(f"| `{key}` | {result} |")
    lines.append("")

    for key, text in diffs.items():
        if not text:
            continue
        lines.append(f"<details><summary>{key} diff</summary>")
        lines.append("")
        lines.append("```diff")
        lines.append(text.rstrip("\n") + "")
        lines.append("```")
        lines.append("</details>")
        lines.append("")

    for item in sync.not_published:
        lines.append(f"- not published: `{item['name']}@{item['version']}`")
    for name in sync.unchecked:
        lines.append(f"- registry unchecked: `{name}`")
    for item in sync.skipped:
        lines.append(f"- left out: `{item['recipe']}` - {item['reason']}")
    return "\n".join(lines).rstrip() + "\n"


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--packages", default="packages", help="recipe tree (default: packages)")
    parser.add_argument("--out-dir", required=True, help="where npm.json / npm.md / report.json go")
    parser.add_argument("--source-repo", default="RuyiRepo/npm-riscv64", help="owner/name for patch links")
    parser.add_argument("--source-branch", default="main", help="branch the patch links point at")
    parser.add_argument("--source-commit", default="", help="short SHA shown in the md footer")
    parser.add_argument("--updated-at", default="", help="epoch seconds (default: now); fixed for goldens")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY, help="read registry to verify against")
    parser.add_argument("--no-registry-check", action="store_true", help="skip the registry lookup")
    parser.add_argument("--registry-timeout", type=int, default=60)
    parser.add_argument("--npm-cache", default="", help="cache dir for the npm lookup (default: a temp dir)")
    parser.add_argument("--existing-json", default="", help="target repository's current npm.json")
    parser.add_argument("--existing-md", default="", help="target repository's current npm.md")
    parser.add_argument("--run-url", default="", help="link to the workflow run, for the PR body")
    parser.add_argument("--summary", default="", help="write a markdown summary here (Actions)")
    return parser.parse_args(argv)


def now_stamp() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp())


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    packages = Path(args.packages)
    out_dir = Path(args.out_dir)
    stamp = int(args.updated_at) if args.updated_at else now_stamp()

    lookup = (
        NoRegistryCheck()
        if args.no_registry_check
        else RegistryLookup(args.registry, timeout=args.registry_timeout, cache_dir=args.npm_cache or None)
    )
    sync = collect(packages, args.source_repo, args.source_branch, lookup)

    json_text = render_json(sync, stamp)
    md_text = render_markdown(sync, stamp, args.source_repo, args.source_branch, args.source_commit)

    problems = problems_with_document(json.loads(json_text))
    # Publishing an empty list would remove every row from both target repositories, and
    # "the registry answered not published for everything" is far more likely to be a
    # mirror having a bad day than three packages really disappearing. Refuse, so a
    # person looks; a row-by-row drop still goes through when other rows survive.
    if sync.not_published and not sync.riscv64:
        problems.append(
            "refusing to publish an empty riscv64 list: every row was dropped as "
            "not published by the registry - check the registry before trusting this run"
        )
    if problems:
        print("[sync] the generated npm.json is invalid, nothing written:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "npm.json").write_text(json_text, encoding="utf-8")
    (out_dir / "npm.md").write_text(md_text, encoding="utf-8")

    stamp_text = datetime.fromtimestamp(stamp, TZ_UTC8).strftime("%Y-%m-%d %H:%M (UTC+8)")
    report: dict = {
        "generated_at": str(stamp),
        "source": {"repo": args.source_repo, "branch": args.source_branch, "commit": args.source_commit},
        "registry": None if args.no_registry_check else args.registry,
        "recipes_seen": sync.recipes_seen,
        "riscv64_rows": len(sync.riscv64),
        "noarch_rows": len(sync.noarch),
        "disabled": sync.disabled,
        "skipped": sync.skipped,
        "not_published": sync.not_published,
        "registry_unchecked": sync.unchecked,
        "derived_base": sync.derived_base,
    }

    changes: dict[str, Change] = {}
    diffs: dict[str, str] = {}
    if args.existing_json or args.existing_md:
        target_home = ("RuyiRepo/RuyiRepo.github.io", "src/data/npm.json")
        target_repo = ("RuyiRepo/ruyirepo", "data/npm.md")
        # A missing target file is the ordinary first run ("this PR creates it"), not
        # an error: the workflow clones a repository where the file may not exist.
        old_json = _read_if_present(args.existing_json)
        old_md = _read_if_present(args.existing_md)
        if args.existing_json:
            change = compare_json(json_text, old_json)
            changes[target_home[1]] = change
            report["home"] = _change_report(change)
            if old_json is not None:
                diffs[target_home[1]] = unified_diff(old_json, json_text, target_home[1])
            (out_dir / "pr-body-home.md").write_text(
                render_pr_body(
                    sync, change, target_home, stamp_text, args.source_repo,
                    args.source_branch, args.source_commit, args.run_url,
                ),
                encoding="utf-8",
            )
        if args.existing_md:
            change = compare_markdown(md_text, old_md)
            changes[target_repo[1]] = change
            report["repo"] = _change_report(change)
            if old_md is not None:
                diffs[target_repo[1]] = unified_diff(
                    normalised_markdown(old_md), normalised_markdown(md_text), target_repo[1]
                )
            (out_dir / "pr-body-repo.md").write_text(
                render_pr_body(
                    sync, change, target_repo, stamp_text, args.source_repo,
                    args.source_branch, args.source_commit, args.run_url,
                ),
                encoding="utf-8",
            )

    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    if args.summary:
        summary = render_summary(sync, changes, stamp_text, diffs)
        Path(args.summary).write_text(summary, encoding="utf-8")

    print(
        f"[sync] {sync.recipes_seen} recipe(s) scanned: {len(sync.riscv64)} riscv64 row(s), "
        f"{len(sync.noarch)} noarch row(s)"
    )
    for item in sync.not_published:
        print(f"[sync] not published: {item['name']}@{item['version']}")
    for name in sync.unchecked:
        print(f"[sync] registry unchecked: {name}")
    for item in sync.skipped:
        print(f"[sync] left out: {item['recipe']} - {item['reason']}")
    for key, change in changes.items():
        if not change.exists:
            print(f"[sync] {key}: does not exist yet (would be created)")
        elif change.timestamp_only:
            print(f"[sync] {key}: no package changes - timestamp only")
        else:
            print(
                f"[sync] {key}: +{len(change.added)} ~{len(change.updated)} "
                f"-{len(change.removed)} ={change.unchanged}"
            )
    return 0


def _read_if_present(path: str) -> str | None:
    """``path``'s text, or ``None`` when it is empty or absent."""
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_file():
        return None
    return candidate.read_text(encoding="utf-8")


def _change_report(change: Change) -> dict:
    return {
        "exists": change.exists,
        "added": change.added,
        "updated": change.updated,
        "removed": change.removed,
        "unchanged": change.unchanged,
        "timestamp_only": change.timestamp_only,
        "previous_updated_at": change.previous_updated_at,
    }


if __name__ == "__main__":  # pragma: no cover - thin wrapper
    raise SystemExit(main())
