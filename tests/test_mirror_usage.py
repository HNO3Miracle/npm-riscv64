"""The recipes follow the wiring, not a copy of an address baked into a snippet.

Two things are checked here, and they are two halves of the same rule
(.dsh/plan.md D43):

* a snippet that fetches upstream's own release (a *baseline*) must get the registry
  from the environment and refuse to run without it. A literal would be a second copy
  of an address, and the copy is what silently reads our republished tarball once
  somebody points the build at a group.
* a snippet that packs or installs a package must not name a registry at all - those
  installs are dependencies, and their address comes from the `.npmrc` the action writes.

The tests execute the snippets with the variable removed rather than grepping for it,
because the failure has to happen *before* anything is downloaded: a step that reports
the wrong registry after cloning a large Rust workspace has already cost the run.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_mirrors as cm  # noqa: E402
import mirrors as mo  # noqa: E402

PACKAGES = REPO_ROOT / "packages"

#: Hosts whose appearance in a snippet means a registry was hardcoded.
REGISTRY_HOSTS = ("registry.npmjs.org", "registry.npmjs.com")


def command_files() -> list[Path]:
    """Every recipe snippet in the repository, version layers and common layers."""
    return sorted(
        path
        for path in PACKAGES.rglob("commands/*")
        if path.is_file() and not path.name.startswith(".")
    )


def run_snippet(path: Path, extra_env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a snippet with a clean environment, minus the npm wiring variables."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RUYI_NPM_", "npm_config_"))
    }
    env.update({"SRC_DIR": "src", "TMP_DIR": ".fetch-tmp"})
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(path)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


class BaselineSnippetTests(unittest.TestCase):
    """A baseline fetch reads the upstream registry from the environment."""

    def setUp(self) -> None:
        import tempfile

        self._dir = tempfile.TemporaryDirectory()
        self.work = Path(self._dir.name)
        self.addCleanup(self._dir.cleanup)

    def test_the_rolldown_wrapper_fetch_refuses_without_the_baseline(self) -> None:
        snippet = PACKAGES / "rolldown/1.3.3/commands/fetch"
        self.assertTrue(snippet.is_file(), snippet)
        result = run_snippet(snippet, {}, self.work)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RUYI_NPM_BASELINE", result.stderr)
        # It must fail before cloning: the message has to arrive without network work.
        self.assertNotIn("route upstream", result.stdout)

    def test_the_rolldown_test_step_refuses_without_the_publish_registry(self) -> None:
        # The packed manifest has to name the registry the publish step writes, so an
        # unset value is a configuration error, not something to guess a default for.
        snippet = PACKAGES / "rolldown/1.3.3/commands/test"
        recipe = PACKAGES / "rolldown/1.3.3"
        result = run_snippet(snippet, {"RECIPE_DIR": str(recipe)}, self.work)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RUYI_NPM_PUBLISH", result.stderr)

    def test_a_baseline_fetch_keeps_a_digest_to_verify_against(self) -> None:
        # The address is not the guarantee; the digest is. A baseline fetch without one
        # would accept whatever the registry answered, including our own republish.
        text = (PACKAGES / "rolldown/1.3.3/commands/fetch").read_text(encoding="utf-8")
        self.assertRegex(text, r"sha(256|512)sum")
        self.assertRegex(text, r'GLUE_SHA512="[0-9a-f]{64,}"')


class LiteralRegistryTests(unittest.TestCase):
    """No snippet carries a registry address of its own."""

    def test_no_command_names_an_upstream_registry(self) -> None:
        # Only live lines count: the recipes explain the baseline policy in comments, and
        # prose must not be mistaken for a hardcoded address.
        offenders: list[str] = []
        for path in command_files():
            for number, code in cm.live_lines(path.read_text(encoding="utf-8")):
                for host in REGISTRY_HOSTS:
                    if host in code:
                        offenders.append(f"{path.relative_to(REPO_ROOT)}:{number} names {host}")
        self.assertEqual(
            offenders,
            [],
            "a snippet must read the registry from the environment (.npmrc / RUYI_NPM_*); "
            "found:\n" + "\n".join(offenders),
        )

    def test_the_rendered_rolldown_action_names_the_baseline_as_a_variable(self) -> None:
        # The rendered fetch step is what the container runs, so the address must be a
        # variable there too - a literal appearing after rendering would mean it came
        # from the recipe rather than from mirrors.yml.
        text = (REPO_ROOT / "tests/golden/rolldown-1.3.3/steps/fetch.sh").read_text(encoding="utf-8")
        self.assertIn("RUYI_NPM_BASELINE", text)
        self.assertEqual(self.registry_mentions(text), [])

    def test_the_rendered_rolldown_test_step_has_no_registry_literal(self) -> None:
        text = (REPO_ROOT / "tests/golden/rolldown-1.3.3/steps/test.sh").read_text(encoding="utf-8")
        self.assertIn("RUYI_NPM_PUBLISH", text)
        self.assertEqual(self.registry_mentions(text), [])

    @staticmethod
    def registry_mentions(text: str) -> list[str]:
        """Registry hosts on live lines; a comment explaining the policy is fine."""
        return [
            f"line {number}: {host}"
            for number, code in cm.live_lines(text)
            for host in REGISTRY_HOSTS
            if host in code
        ]


class DrillTests(unittest.TestCase):
    """The rehearsal adds flags and nothing else (.dsh/plan.md D43)."""

    def plan(self, drill: str):
        import mirror_drill as md

        return md.docker_args(drill, mo.load(REPO_ROOT, environ={}))

    def test_no_drill_adds_nothing(self) -> None:
        self.assertEqual(self.plan("none"), [])

    def test_the_dependency_drill_blocks_the_baseline_host(self) -> None:
        args = self.plan("dependencies")
        self.assertEqual(args, ["--add-host", "registry.npmjs.org:127.0.0.1"])

    def test_the_baseline_drill_blocks_the_dependency_host(self) -> None:
        args = self.plan("baseline")
        self.assertEqual(len(args), 2)
        self.assertEqual(args[0], "--add-host")
        self.assertTrue(args[1].endswith(":127.0.0.1"))
        # A block is host-level: the drill takes the dependency registry's host, which is
        # where an install would connect. Blocking it is the run that has to fail.
        wiring = mo.load(REPO_ROOT, environ={})
        self.assertEqual(args[1], f"{mo.host_of(wiring.npm.dependencies)}:127.0.0.1")

    def test_the_hosts_come_from_the_wiring_file(self) -> None:
        import mirror_drill as md
        import tempfile

        config = """\
ecosystems:
  npm:
    dependencies: https://deps.example.com/repo/
    baseline: https://upstream.example.com/npm
    publish: https://deps.example.com/repo/
    auth: none
    token_env: ""
out_of_scope:
  - crates.io
"""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "mirrors.yml").write_text(config, encoding="utf-8")
            mirror = mo.load(Path(tmp), environ={})
            self.assertEqual(
                md.docker_args("dependencies", mirror),
                ["--add-host", "upstream.example.com:127.0.0.1"],
            )

    def test_the_action_reads_the_flags_as_an_array(self) -> None:
        # A string would split badly on a value with a space, so the action serialises one
        # flag per line and reads it with mapfile in each step.
        template = (REPO_ROOT / ".github/templates/action.template.yml").read_text(encoding="utf-8")
        self.assertIn("mapfile -t docker_args", template)
        # Every *recipe* run mounts the workspace ($GITHUB_WORKSPACE:/w); the probe runs
        # that only report uname or resolve the image do not need the drill flags. So the
        # count that has to match is the mounts, and it includes the optional coverage
        # step (CX9) - a container run like any other, and equally reachable by a drill.
        runs = template.count('-v "$GITHUB_WORKSPACE:/w"')
        forwarded = template.count('${docker_args[@]+"${docker_args[@]}"}')
        self.assertEqual(
            forwarded,
            runs,
            "every container run in the template has to forward the rehearsal flags",
        )


if __name__ == "__main__":
    unittest.main()
