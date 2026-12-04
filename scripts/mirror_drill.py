#!/usr/bin/env python3
"""Plan a mirror rehearsal: which registry host a run should be unable to reach.

The build uses two npm registries for two different jobs (.dsh/plan.md D43), and there is
no single rehearsal that proves both:

* drill ``dependencies`` blocks the *baseline* host. Everything a recipe installs while
  building or testing has to keep working from the group - which is the claim the mirror
  wiring makes - because the steps that need upstream's release are the fetched ones, and
  those are skipped by a cache hit.
* drill ``baseline`` blocks the *dependency* host. The result is expected to be **red**:
  a fetch has to reach upstream's tarball. A green run here means the baseline quietly
  came from the group, which is the failure this whole arrangement exists to prevent.

The hosts come from ``mirrors.yml``, so this file holds no address of its own and the
lint does not have to special-case it.

Usage::

    mirror_drill.py --drill dependencies >> "$GITHUB_ENV"
    mirror_drill.py --drill baseline --explain
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mirrors as mo  # noqa: E402

DRILLS = ("none", "dependencies", "baseline")

#: A blocked host resolves to the container itself, so every connection to it fails at
#: once - no DNS guessing, no half-working proxy path.
BLACKHOLE = "127.0.0.1"

#: The variable the action reads to add these flags to every container run.
ENV_DOCKER_ARGS = "RISCV_DOCKER_ARGS"

EXPLANATIONS = {
    "none": "no host is blocked",
    "dependencies": (
        "the baseline registry is unreachable: dependency installs must still succeed "
        "from the group (run with a cached tree, so fetch does not need upstream)"
    ),
    "baseline": (
        "the dependency registry is unreachable: the fetch must FAIL loudly because a "
        "baseline is upstream's tarball - a green run here means the wiring is broken"
    ),
}


def blocked_hosts(drill: str, mirror: mo.MirrorConfig) -> list[str]:
    """Which hosts this drill makes unreachable."""
    if drill == "dependencies":
        return [mo.host_of(mirror.npm.baseline)]
    if drill == "baseline":
        return [mo.host_of(mirror.npm.dependencies)]
    return []


def docker_args(drill: str, mirror: mo.MirrorConfig) -> list[str]:
    """The extra ``docker run`` flags for this drill, in a fixed order."""
    args: list[str] = []
    for host in blocked_hosts(drill, mirror):
        args.extend(["--add-host", f"{host}:{BLACKHOLE}"])
    return args


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan a mirror rehearsal")
    parser.add_argument("--drill", default="none", choices=DRILLS)
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument(
        "--explain",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="print what the drill proves to stderr (default: on)",
    )
    args = parser.parse_args(argv)

    try:
        mirror = mo.load(Path(args.root))
    except mo.MirrorsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    flags = docker_args(args.drill, mirror)
    if args.explain and args.drill != "none":
        blocked = ", ".join(blocked_hosts(args.drill, mirror))
        print(f"mirror drill '{args.drill}': {EXPLANATIONS[args.drill]}", file=sys.stderr)
        print(f"  blocking: {blocked} ({BLACKHOLE})", file=sys.stderr)

    # One line for $GITHUB_ENV: the action splits it on whitespace into a bash array.
    print(f"{ENV_DOCKER_ARGS}={' '.join(flags)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
