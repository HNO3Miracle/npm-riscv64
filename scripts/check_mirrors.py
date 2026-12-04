#!/usr/bin/env python3
"""Two-sided lint for the npm wiring (.dsh/plan.md D43, rule M6).

The build reads npm packages from two different registries on purpose, so a single
"is this host allowed" list cannot describe the rule. What decides is the *context*:

* a **baseline** - upstream's own published release that our tarball is built on. The
  recipe may name the upstream host, and must verify it (`.stat base.integrity`, or a
  pinned ``sha256sum``/``sha512sum`` in the fetch step). Pointing a baseline at the
  group is the mistake this rule exists for: in a group the same name@version is our
  modified tarball, and the group reports no ``dist.integrity``, so a checksum taken
  from it would not fail - it would be skipped.
* a **dependency** - anything a step installs while building or testing. Its address
  comes from the environment (the generated ``.npmrc`` and the ``RUYI_NPM_*`` variables
  the action sets), so a literal registry URL in a snippet, a template or a generated
  script is a second copy of an address that will not move when the mirror does.

Hosts listed under ``out_of_scope`` in mirrors.yml are ignored: cargo, rustup, apt,
container images and git clones are deliberately not wired, and this check must be able
to tell that apart from something forgotten.

Comments are not code: a line whose registry mention is prose (explaining the baseline)
is not a problem, while a live line is. That is what lets the recipes document the rule
they follow without tripping over it.

Usage::

    check_mirrors.py --root .            # the whole repository
    check_mirrors.py --root . --quiet    # only problems and the summary
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mirrors as mo  # noqa: E402
import recipe_lib as rl  # noqa: E402

#: Hosts that identify a registry even when the wiring names neither: catching one of
#: these in a dependency context is always a hardcoded address.
KNOWN_REGISTRY_HOSTS = ("registry.npmjs.org", "registry.npmjs.com")

#: Steps that install dependencies. ``fetch`` is special: it may legitimately download a
#: baseline tarball, which the digest rule below allows. ``publish`` runs on the host and
#: reads its target from .stat, so a literal there is a publish target, not a dependency.
DEPENDENCY_STEPS = ("build", "test", "patch", "verify", "install")

#: Recipes live here, relative to the repository root (the CLI accepts either the
#: repository root or this directory, because the renderer and the detector take it).
PACKAGES_DIR = "packages"

#: Template and script files that end up inside an action or a rendered step.
TEMPLATE_GLOBS = (".github/templates/*.yml", "scripts/*_template.sh", "scripts/auth_function.sh")

#: A registry URL in live text.
URL_PATTERN = re.compile(r"https?://[^\s\'\"<>()`]+")

#: A digest check a baseline fetch has to carry.
DIGEST_PATTERN = re.compile(r"sha(256|512)sum")

#: Fields of ``.stat`` whose value is a baseline tarball.
BASELINE_KEYS = ("npm.registry", "base.url")


@dataclass(frozen=True)
class Problem:
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


def live_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line number, text)`` for lines that are code, not comments.

    A ``#`` starting a word is a comment in shell and in YAML, which is what the recipes
    and templates are written in. Prose that explains the baseline policy stays
    readable, and only what actually executes is judged.
    """
    for number, line in enumerate(text.splitlines(), start=1):
        code = line.split("#", 1)[0] if re.match(r"\s*#", line) or " #" in line else line
        if line.lstrip().startswith("#"):
            continue
        yield number, code


def urls_in(text: str) -> list[tuple[int, str]]:
    """Every http(s) URL in the live text of ``text``, with its line number."""
    found: list[tuple[int, str]] = []
    for number, code in live_lines(text):
        for match in URL_PATTERN.finditer(code):
            found.append((number, match.group(0).rstrip(".,;)")))
    return found


def host_is(url: str, host: str) -> bool:
    return mo.host_matches(url, host)


def registry_hosts(mirror: mo.MirrorConfig) -> tuple[str, ...]:
    """Hosts that mean "a registry", for the purpose of catching a hardcoded address."""
    return tuple(
        mo.host_of(url)
        for url in (mirror.npm.dependencies, mirror.npm.baseline, mirror.npm.publish)
    ) + KNOWN_REGISTRY_HOSTS


def allow_entries(stat: dict) -> list[tuple[str, str]]:
    """``.stat mirrors.allow`` entries as ``(pattern, reason)`` pairs."""
    section = stat.get("mirrors")
    if not isinstance(section, dict):
        return []
    entries = section.get("allow") or []
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if isinstance(entry, str):
            pairs.append((entry, ""))
        elif isinstance(entry, dict):
            target = str(entry.get("url") or entry.get("host") or "")
            pairs.append((target, str(entry.get("reason") or "")))
    return pairs


def is_allowed(allow: list[tuple[str, str]], url: str) -> bool:
    for pattern, reason in allow:
        if not pattern or not reason:
            continue
        if host_is(url, pattern) or mo.normalize_url(url, "snippet URL") == mo.normalize_url(
            pattern, "mirrors.allow"
        ):
            return True
    return False


def validate_allow(where: str, allow: list[tuple[str, str]]) -> list[Problem]:
    problems: list[Problem] = []
    for pattern, reason in allow:
        if not pattern:
            problems.append(Problem(where, "mirrors.allow has an entry without a url or host"))
        elif not reason.strip():
            problems.append(
                Problem(
                    where,
                    f"mirrors.allow exempts '{pattern}' without a reason; an exception "
                    "nobody explained cannot be reviewed",
                )
            )
    return problems


def check_stat(target: rl.Target, stat: dict, mirror: mo.MirrorConfig) -> list[Problem]:
    """The declared addresses in ``.stat``: baselines, publish targets, exemptions."""
    where = f"{target.ident}/.stat"
    problems: list[Problem] = []
    allow = allow_entries(stat)
    problems.extend(validate_allow(where, allow))

    baseline_host = mo.host_of(mirror.npm.baseline)
    npm_section = stat.get("npm") if isinstance(stat.get("npm"), dict) else {}
    declared = str(npm_section.get("registry") or "")
    if declared:
        # The generated npm route fetches upstream's tarball: that is a baseline.
        if not host_is(declared, baseline_host):
            problems.append(
                Problem(
                    where,
                    f"npm.registry points at {mo.host_of(declared)}; the npm source route "
                    f"fetches upstream's release, so it must stay on {baseline_host} "
                    "(in a group the same name@version is this project's tarball, and the "
                    "registry reports no dist.integrity to check it against)",
                )
            )

    for entry in stat.get("npm_publish") or []:
        if not isinstance(entry, dict):
            continue
        base = entry.get("base") if isinstance(entry.get("base"), dict) else {}
        base_url = str(base.get("url") or "")
        if base_url:
            if is_allowed(allow, base_url):
                continue
            if not host_is(base_url, baseline_host):
                problems.append(
                    Problem(
                        where,
                        f"npm_publish[{entry.get('name')}].base.url points at "
                        f"{mo.host_of(base_url)}; a published tarball is built on upstream's "
                        f"release, so the baseline has to come from {baseline_host}",
                    )
                )
        registry = str(entry.get("registry") or "")
        mismatch = mo.publish_mismatch(mirror, registry)
        if mismatch:
            problems.append(Problem(where, mismatch))
    return problems


def check_snippet(
    path: Path, name: str, mirror: mo.MirrorConfig, allow: list[tuple[str, str]]
) -> list[Problem]:
    """A recipe snippet: dependencies never name a registry, baselines must be verified."""
    where = str(path)
    text = path.read_text(encoding="utf-8")
    problems: list[Problem] = []

    dependency_host = mo.host_of(mirror.npm.dependencies)
    publish_host = mo.host_of(mirror.npm.publish)
    baseline_host = mo.host_of(mirror.npm.baseline)

    for number, url in urls_in(text):
        if is_allowed(allow, url):
            continue
        if mirror.is_out_of_scope(url):
            continue
        host = mo.host_of(url)

        if name in DEPENDENCY_STEPS:
            if host in registry_hosts(mirror):
                problems.append(
                    Problem(
                        f"{where}:{number}",
                        f"installs dependencies from {host}; the address comes from the "
                        "generated .npmrc and the RUYI_NPM_* variables, so a snippet has "
                        "to use the configured registry instead of a literal one",
                    )
                )
            continue

        if name != "fetch":
            continue

        # fetch: the one place a registry URL may legitimately appear, for a baseline.
        if host == dependency_host:
            problems.append(
                Problem(
                    f"{where}:{number}",
                    f"fetches a baseline from {host}, the dependency registry; upstream's "
                    "release has to come from the baseline registry, or this project's own "
                    "republished tarball answers instead",
                )
            )
        elif host == publish_host:
            problems.append(
                Problem(
                    f"{where}:{number}",
                    f"fetches a baseline from {host}, the registry this project publishes to; "
                    "that is our own package, not upstream's",
                )
            )
        elif host == baseline_host and not DIGEST_PATTERN.search(text):
            problems.append(
                Problem(
                    f"{where}:{number}",
                    f"fetches from {host} without a sha256sum/sha512sum check; the digest is "
                    "what proves the tarball is upstream's, and the registry will not "
                    "report one for checks that would notice",
                )
            )
    return problems


def check_template(path: Path, mirror: mo.MirrorConfig) -> list[Problem]:
    """Templates and generated scripts take their registry from the renderer."""
    where = str(path)
    problems: list[Problem] = []
    text = path.read_text(encoding="utf-8")
    for number, url in urls_in(text):
        if mirror.is_out_of_scope(url):
            continue
        if mo.host_of(url) in registry_hosts(mirror):
            problems.append(
                Problem(
                    f"{where}:{number}",
                    f"names {mo.host_of(url)} literally; a template has to take the registry "
                    "from the renderer ({{mirror.npm.*}}) so a mirror move stays one edit",
                )
            )
    return problems


def check_all(root: Path) -> tuple[int, list[Problem], list[str]]:
    """Check the repository at ``root``. Returns ``(recipes checked, problems, notices)``."""
    root = Path(root).resolve()
    mirror = mo.load(root)
    packages = root / PACKAGES_DIR if (root / PACKAGES_DIR).is_dir() else root

    problems: list[Problem] = []
    notices: list[str] = []
    checked = 0

    for target in rl.enumerate_targets(packages):
        checked += 1
        stat = rl.load_stat(target)
        allow = allow_entries(stat)
        problems.extend(check_stat(target, stat, mirror))
        layers = rl.resolve_layers(packages, target)
        for name, path in sorted(layers.commands.items()):
            problems.extend(check_snippet(path, name, mirror, allow))

    for pattern in TEMPLATE_GLOBS:
        for path in sorted(root.glob(pattern)):
            problems.extend(check_template(path, mirror))

    if mirror.unwired:
        notices.append(
            "declared in mirrors.yml but not wired: " + ", ".join(mirror.unwired)
        )
    return checked, problems, notices


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the npm dependency wiring")
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="only report problems and the summary",
    )
    args = parser.parse_args(argv)

    try:
        checked, problems, notices = check_all(Path(args.root))
    except mo.MirrorsError as exc:
        print(f"[FAIL] {exc}")
        return 1

    if not args.quiet:
        mirror = mo.load(Path(args.root))
        for line in mo.describe(mirror):
            print(f"[ info ] {line}")
        for notice in notices:
            print(f"[ warn ] {notice}")
    for problem in problems:
        print(f"[FAIL] {problem}")
    print(
        f"checked {checked} recipe(s) and {len(list(Path(args.root).glob('.github/templates/*.yml')))} "
        f"template(s) against mirrors.yml, {len(problems)} problem(s)"
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
