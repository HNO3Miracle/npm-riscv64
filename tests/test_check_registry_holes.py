"""Checks for the registry-hole detector (scripts/check_registry_holes.py).

The defect this tool exists for is a registry serving a *stripped* tarball under a
correct name and version (measured 2026-12-03: ``yargs@17.7.3`` without
``build/index.cjs``, ``esbuild@0.28.1`` as three files instead of seven). npm cannot
catch it, because the metadata for those versions carries no ``dist.integrity`` at all -
there is nothing to verify against - so the check has to come from outside the installer.

What is worth testing is the part that decides *which* versions to report and *whether*
the contents really differ: the fingerprint (integrity missing where the baseline has
one), and the file-list comparison. The network calls are replaced, so the tests run
offline and do not depend on a registry being up.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_registry_holes as crh  # noqa: E402
import mirrors as mo  # noqa: E402

INTACT = "sha512-abc"
"""An integrity the baseline reports and the registry keeps."""


def metadata(versions: dict) -> dict:
    """A registry document shaped like npm's, from ``{version: dist}``."""
    return {"name": "demo", "versions": {v: {"dist": d} for v, d in versions.items()}}


def tarball_bytes(files: list[str]) -> bytes:
    """A gzipped tarball containing ``files``, each with one byte of content."""
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        for name in files:
            body = b"x"
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return payload.getvalue()


class VersionsWithoutIntegrityTests(unittest.TestCase):
    """The fingerprint: a version whose dist has no integrity at all."""

    def test_a_version_with_an_integrity_is_not_a_hole(self):
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT, "size": 10}})
        self.assertEqual(crh.versions_without_integrity(doc), [])

    def test_a_version_without_an_integrity_is_reported_with_its_size(self):
        doc = metadata(
            {
                "1.0.0": {"tarball": "u", "integrity": INTACT},
                "1.0.1": {"tarball": "u", "size": 2408},
            }
        )
        self.assertEqual(crh.versions_without_integrity(doc), [("1.0.1", 2408)])

    def test_an_empty_integrity_counts_as_missing(self):
        # A registry that writes ``integrity: ""`` is as unverifiable as one that omits
        # the field, and npm treats both as "nothing to check".
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": ""}})
        self.assertEqual(crh.versions_without_integrity(doc), [("1.0.0", None)])

    def test_a_version_without_a_dist_is_skipped(self):
        # Metadata for a version with no dist is broken in a different way; reporting it
        # here would bury the finding this tool is looking for.
        doc = {"versions": {"1.0.0": {"name": "demo"}, "1.0.1": {"dist": "not-a-dict"}}}
        self.assertEqual(crh.versions_without_integrity(doc), [])

    def test_a_package_with_no_versions_reports_nothing(self):
        self.assertEqual(crh.versions_without_integrity({}), [])


class BaselineTests(unittest.TestCase):
    """What the baseline says about the same version decides how the hole reads."""

    def test_the_baseline_integrity_is_read_when_present(self):
        doc = metadata({"1.0.0": {"integrity": INTACT}})
        self.assertEqual(crh.baseline_integrity(doc, "1.0.0"), INTACT)

    def test_a_version_the_baseline_does_not_have_reports_none(self):
        self.assertIsNone(crh.baseline_integrity(metadata({"1.0.0": {}}), "2.0.0"))

    def test_a_hole_says_whether_the_baseline_could_have_verified_it(self):
        inherited = crh.Hole("demo", "1.0.0", None, INTACT)
        orphan = crh.Hole("demo", "1.0.0", None, None)
        self.assertTrue(inherited.inherited_integrity)
        self.assertIn("the registry dropped it", inherited.line())
        self.assertFalse(orphan.inherited_integrity)
        self.assertIn("no baseline integrity either", orphan.line())


class FileListTests(unittest.TestCase):
    """The second half: what the served tarball actually contains."""

    def test_list_files_reads_regular_file_entries(self):
        payload = tarball_bytes(["package/package.json", "package/lib/main.js"])
        self.assertEqual(
            crh.list_files(payload),
            ["package/lib/main.js", "package/package.json"],
        )

    def test_compare_reports_the_files_the_baseline_has_and_the_registry_lacks(self):
        served = ["package/package.json", "package/README.md"]
        truth = ["package/package.json", "package/README.md", "package/lib/main.js"]
        self.assertEqual(crh.compare_file_lists(served, truth), ("package/lib/main.js",))

    def test_an_identical_file_list_is_not_a_mismatch(self):
        files = ["package/package.json"]
        self.assertEqual(crh.compare_file_lists(files, files), ())

    def test_a_whole_directory_missing_reports_each_file(self):
        served = ["package/package.json"]
        truth = ["package/package.json", "package/bin/esbuild", "package/lib/main.js"]
        missing = crh.compare_file_lists(served, truth)
        self.assertEqual(missing, ("package/bin/esbuild", "package/lib/main.js"))


class CheckPackageTests(unittest.TestCase):
    """The whole path for one package, with the network replaced."""

    def check(self, grouped: dict, upstream: dict, verify: bool) -> crh.Findings:
        def fake_metadata(base: str, package: str, timeout: int = 0) -> dict:
            return grouped if "group" in base else upstream

        original = crh.fetch_metadata
        crh.fetch_metadata = fake_metadata
        try:
            return crh.check_package("demo", "https://group.example.com", "https://baseline.example.com", verify=verify)
        finally:
            crh.fetch_metadata = original

    def test_a_clean_package_reports_nothing(self):
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        findings = self.check(doc, doc, verify=False)
        self.assertTrue(findings.empty)

    def test_a_hole_is_reported_without_downloading_when_verify_is_off(self):
        grouped = metadata({"1.0.0": {"tarball": "u", "size": 2408}})
        upstream = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        findings = self.check(grouped, upstream, verify=False)
        self.assertEqual(len(findings.holes), 1)
        self.assertEqual(findings.mismatches, ())
        self.assertTrue(findings.holes[0].inherited_integrity)


class SuspectTagTests(unittest.TestCase):
    """The dist-tag finding, which is what explains *which* version got installed.

    npm-pick-manifest returns ``versions[dist-tags.latest]`` as soon as that version
    satisfies the requested range, before any "highest version" sort. So a ``latest``
    pointing at a repacked copy beats a higher intact version that is present in the
    same document - measured on esbuild (latest 0.28.1 vs npmjs's 0.28.2) and yargs.
    """

    def test_a_latest_that_points_at_a_hole_is_reported(self):
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}, "1.0.1": {"tarball": "u"}})
        doc["dist-tags"] = {"latest": "1.0.1"}
        tags = crh.suspect_tags(doc)
        self.assertEqual([(tag.tag, tag.version) for tag in tags], [("latest", "1.0.1")])

    def test_a_latest_that_points_at_an_intact_version_is_not_reported(self):
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        doc["dist-tags"] = {"latest": "1.0.0"}
        self.assertEqual(crh.suspect_tags(doc), [])

    def test_other_tags_are_reported_too(self):
        # yargs keeps latest-17 next to latest, and both pointed at 17.7.3.
        doc = metadata({"1.0.0": {"tarball": "u"}})
        doc["dist-tags"] = {"latest": "1.0.0", "latest-17": "1.0.0", "next": "2.0.0-alpha.0"}
        tags = crh.suspect_tags(doc)
        self.assertEqual({tag.tag for tag in tags}, {"latest", "latest-17"})

    def test_a_package_without_dist_tags_reports_nothing(self):
        self.assertEqual(crh.suspect_tags(metadata({"1.0.0": {"tarball": "u"}})), [])

    def test_the_line_says_why_it_matters(self):
        tag = crh.TagHole("esbuild", "latest", "0.28.1")
        self.assertIn("range installs land here", tag.line())


class AddressTests(unittest.TestCase):
    """Which addresses are inspected: the flags win over mirrors.yml."""

    def config(self) -> mo.MirrorConfig:
        root = Path(tempfile.mkdtemp())
        (root / "mirrors.yml").write_text(
            "ecosystems:\n"
            "  npm:\n"
            "    dependencies: https://group.example.com/repository/npm-group\n"
            "    baseline: https://registry.example.com\n"
            "    publish: https://group.example.com/repository/npm-local/\n"
            "out_of_scope:\n"
            "  - crates.io\n",
            encoding="utf-8",
        )
        return mo.load(root, environ={})

    def test_the_wiring_is_used_when_no_flag_is_given(self):
        args = argparse.Namespace(registry=None, baseline=None)
        self.assertEqual(
            crh.resolved_addresses(args, self.config()),
            ("https://group.example.com/repository/npm-group", "https://registry.example.com"),
        )

    def test_a_flag_wins_and_a_trailing_slash_is_dropped(self):
        args = argparse.Namespace(registry="https://other.example.com/", baseline="https://b.example.com/")
        self.assertEqual(
            crh.resolved_addresses(args, self.config()),
            ("https://other.example.com", "https://b.example.com"),
        )


class CliTests(unittest.TestCase):
    """The exit status is the point of a drill: 1 when something is wrong."""

    def run_cli(self, grouped: dict, upstream: dict, extra: list[str]) -> tuple[int, str]:
        def fake_fetch_metadata(base: str, package: str, timeout: int = 0) -> dict:
            return grouped if "group" in base else upstream

        original = crh.fetch_metadata
        crh.fetch_metadata = fake_fetch_metadata
        try:
            import contextlib

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                status = crh.main(
                    ["--package", "demo", "--registry", "https://group.example.com", "--baseline", "https://baseline.example.com", *extra]
                )
            return status, buffer.getvalue()
        finally:
            crh.fetch_metadata = original

    def test_a_hole_fails_the_run(self):
        grouped = metadata({"1.0.0": {"tarball": "u"}})
        upstream = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        status, output = self.run_cli(grouped, upstream, [])
        self.assertEqual(status, 1)
        self.assertIn("demo@1.0.0", output)

    def test_a_clean_registry_passes(self):
        doc = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        status, _ = self.run_cli(doc, doc, [])
        self.assertEqual(status, 0)

    def test_json_output_carries_the_findings(self):
        grouped = metadata({"1.0.0": {"tarball": "u", "size": 3}})
        upstream = metadata({"1.0.0": {"tarball": "u", "integrity": INTACT}})
        status, output = self.run_cli(grouped, upstream, ["--json"])
        self.assertEqual(status, 1)
        document = json.loads(output)
        self.assertEqual(document["holes"][0]["version"], "1.0.0")
        self.assertEqual(document["holes"][0]["size"], 3)

    def test_package_is_required(self):
        # The tool must not decide on its own which packages matter: a scan of the
        # whole registry is a different, much larger question.
        with self.assertRaises(SystemExit) as caught:
            crh.main([])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
