#!/usr/bin/env python3
"""Regenerate the npm support list snapshots (``tests/golden/ruyirepo``).

The snapshots are the review surface for this generator: a change to a recipe, to the
link rules, or to the table layout shows up as a diff in review instead of shipping
silently. Regenerate deliberately, then read the diff:

    python3 tests/regen_ruyirepo_golden.py && git diff -- tests/golden/ruyirepo
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ruyirepo_sync as sync  # noqa: E402

GOLDEN = REPO_ROOT / "tests/golden/ruyirepo"
#: Same fixed instant the tests use, so the snapshots hold no wall-clock time.
FIXED_STAMP = 1796007600
FIXED_COMMIT = "a1b2c3d"


class FixedLookup:
    """The recipes are published; the lookup is stubbed so goldens need no network."""

    PUBLISHED = {
        "bufferutil": ["4.2.0"],
        "rolldown": ["1.3.3"],
        "utf-8-validate": ["6.0.6"],
        # codex is not on the registry yet; listing it here keeps the snapshot a review
        # surface for the row this recipe will publish, instead of leaving the only
        # single-build/two-libc row out of the snapshot until after the fact.
        "@openai/codex": ["0.174.0"],
    }

    def versions(self, package: str) -> list[str] | None:
        return self.PUBLISHED.get(package, [])


def main() -> int:
    result = sync.collect(REPO_ROOT / "packages", "RuyiRepo/npm-riscv64", "main", FixedLookup())
    GOLDEN.mkdir(parents=True, exist_ok=True)
    (GOLDEN / "npm.json").write_text(sync.render_json(result, FIXED_STAMP), encoding="utf-8")
    (GOLDEN / "npm.md").write_text(
        sync.render_markdown(result, FIXED_STAMP, "RuyiRepo/npm-riscv64", "main", FIXED_COMMIT),
        encoding="utf-8",
    )
    print(f"golden written: {GOLDEN} ({len(result.riscv64)} row(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
