#!/usr/bin/env python3
"""Does this recipe claim hardware verification?

The publish job renders the hardware action per recipe, and the hardware run only knows
what the published artifacts told it. That render used to happen for *every* recipe, so a
recipe with no ``physical:`` section - or one whose ``verify`` snippet was never written -
failed at publish time, i.e. after the merge that could have caught it. This script is the
single answer both sides consult:

* exit 0 - the recipe claims hardware verification, and every snippet the physical
  template needs is present: the publish job renders the action;
* exit 1 - it does not claim it: nothing is rendered, nothing is scheduled on silicon.

The requirement itself is not restated here; it comes from ``recipe_lib`` so the script
cannot disagree with the renderer.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recipe_lib as rl  # noqa: E402
import render  # noqa: E402


def claim(root: Path, pkg: str, ver: str) -> tuple[bool, str]:
    """Return (claims, reason). ``reason`` explains a refusal and is empty otherwise."""
    target = rl.find_target(root, pkg, ver)
    stat = rl.load_stat(target)
    if not stat.get("physical"):
        return False, "no physical: section in .stat (registry, auth, source)"
    layers = rl.resolve_layers(root, target)
    missing = [
        name
        for name in rl.required_snippets_for(render.DEFAULT_PHYSICAL_TEMPLATE.rsplit("/", 1)[-1])
        if name not in layers.commands
    ]
    if missing:
        # A recipe that declares physical: has promised a hardware check. Skipping the
        # render would quietly deliver a package nobody verifies, so this is a claim
        # *with a hole in it*, and the caller has to treat it as a mistake rather than
        # as "not claimed".
        return True, f"commands/{', commands/'.join(missing)} missing"
    return True, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pkg", required=True)
    parser.add_argument("--ver", required=True)
    parser.add_argument("--root", default="packages")
    args = parser.parse_args(argv)

    root = Path(args.root)
    claims, reason = claim(root, args.pkg, args.ver)
    if claims and reason:
        print(f"{args.pkg}@{args.ver}: claims hardware verification but {reason}")
        print("  the hardware run would verify nothing; write the snippet or drop the")
        print("  physical: section")
        return 2
    if not claims:
        print(f"{args.pkg}@{args.ver}: no hardware verification ({reason})")
        return 1
    print(f"{args.pkg}@{args.ver}: claims hardware verification")
    return 0


if __name__ == "__main__":
    sys.exit(main())
