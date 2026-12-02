"""Checks for the wiring lint (scripts/check_mirrors.py).

The rule is two-sided on purpose (.dsh/plan.md D43, M6), so the tests are too: a
dependency that names a registry has to fail, and a baseline that names the wrong
registry has to fail as well - with the digest rule sitting between them, because a
baseline's only real guarantee is the checksum.

A comment explaining the policy must not fail the lint. That is not a convenience: the
recipes document why they read upstream's release rather than the group, and a check
that punished the explanation would push that reasoning out of the code.
"""

from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_mirrors as cm  # noqa: E402
import mirrors as mo  # noqa: E402

MIRRORS = """\
ecosystems:
  npm:
    dependencies: https://group.example.com/repository/npm-group
    baseline: https://registry.npmjs.org
    publish: https://group.example.com/repository/npm-local
    auth: none
    token_env: ""
out_of_scope:
  - crates.io
  - github.com
"""

STAT = """\
upstream:
  repo: https://github.com/example/demo
  ref: v1.0.0

artifacts:
  path: build/Release/*.node

npm_publish:
  - role: main
    name: "@demo/demo"
    version: 1.0.0
    dir: .
    registry: https://group.example.com/repository/npm-local/
    generate_manifest: true
"""


class FixtureRepo:
    """A repository with one recipe, written per test."""

    def __init__(self, root: Path):
        self.root = root
        self.packages = root / "packages"

    def write(self, relative: str, content: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
        return path

    def recipe(self, stat: str = STAT, **snippets: str) -> None:
        self.write("packages/demo/1.0.0/.stat", stat)
        for name, body in snippets.items():
            self.write(f"packages/demo/1.0.0/commands/{name}", body)


class LintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.repo = FixtureRepo(Path(self._dir.name))
        self.repo.write("mirrors.yml", MIRRORS)
        self.repo.write(".github/templates/action.template.yml", "name: x\n")

    def tearDown(self) -> None:
        self._dir.cleanup()

    def problems(self) -> list[str]:
        _, problems, _ = cm.check_all(self.repo.root)
        return [str(problem) for problem in problems]

    def test_a_clean_repository_has_no_problems(self) -> None:
        self.repo.recipe(build="echo build\n", test="echo test\n")
        self.assertEqual(self.problems(), [])

    def test_the_real_repository_is_clean(self) -> None:
        checked, problems, _ = cm.check_all(REPO_ROOT)
        self.assertGreaterEqual(checked, 3)
        self.assertEqual([str(problem) for problem in problems], [])


class DependencyRuleTests(LintTests):
    """A step that installs packages must not name a registry."""

    def test_a_hardcoded_upstream_registry_in_build_fails(self) -> None:
        self.repo.recipe(
            build="npm install node-gyp --registry https://registry.npmjs.org\n",
            test="echo test\n",
        )
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("installs dependencies", problems[0])
        self.assertIn("registry.npmjs.org", problems[0])
        self.assertIn(".npmrc", problems[0])

    def test_the_group_itself_is_also_a_literal(self) -> None:
        # Pointing at the right registry by hand is still a copy of the address.
        self.repo.recipe(
            build="npm install --registry https://group.example.com/repository/npm-group\n",
            test="echo test\n",
        )
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("group.example.com", problems[0])

    def test_a_comment_explaining_the_policy_is_not_a_problem(self) -> None:
        # The recipes are allowed to say why a baseline comes from upstream.
        self.repo.recipe(
            build="# never registry.npmjs.org here: the .npmrc carries the registry\necho build\n",
            test="# see mirrors.yml for registry.npmjs.org\necho test\n",
        )
        self.assertEqual(self.problems(), [])

    def test_an_out_of_scope_host_is_ignored(self) -> None:
        # github.com is listed as deliberately unwired; the lint must not confuse
        # "not wired" with "forgotten".
        self.repo.recipe(
            build="git clone https://github.com/example/demo\n",
            test="echo test\n",
        )
        self.assertEqual(self.problems(), [])


class BaselineRuleTests(LintTests):
    """A fetch may download upstream's release, and must verify it."""

    def test_a_baseline_without_a_digest_fails(self) -> None:
        self.repo.recipe(
            build="echo build\n",
            test="echo test\n",
            fetch="curl -fsSL -o glue.tgz https://registry.npmjs.org/demo/-/demo-1.0.0.tgz\n",
        )
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("sha256sum", problems[0])

    def test_a_baseline_with_a_digest_passes(self) -> None:
        self.repo.recipe(
            build="echo build\n",
            test="echo test\n",
            fetch=(
                'curl -fsSL -o glue.tgz https://registry.npmjs.org/demo/-/demo-1.0.0.tgz\n'
                'echo "abc  glue.tgz" | sha512sum -c -\n'
            ),
        )
        self.assertEqual(self.problems(), [])

    def test_a_baseline_fetched_from_the_group_fails(self) -> None:
        # The measured trap: in a group the same name@version is our own tarball.
        self.repo.recipe(
            build="echo build\n",
            test="echo test\n",
            fetch=(
                "curl -fsSL -o glue.tgz https://group.example.com/repository/npm-group/demo/-/demo-1.0.0.tgz\n"
                'echo "abc  glue.tgz" | sha512sum -c -\n'
            ),
        )
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("dependency registry", problems[0])


class StatRuleTests(LintTests):
    """Declared addresses are judged by what they are used for."""

    def test_a_baseline_tarball_from_the_group_fails(self) -> None:
        stat = STAT.replace(
            '    registry: https://group.example.com/repository/npm-local/',
            "    base:\n"
            "      kind: upstream-tarball\n"
            "      url: https://group.example.com/repository/npm-group/bufferutil/-/bufferutil-4.2.0.tgz\n"
            "    registry: https://group.example.com/repository/npm-local/",
        )
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("base.url", problems[0])

    def test_a_baseline_tarball_from_upstream_passes(self) -> None:
        stat = STAT.replace(
            '    registry: https://group.example.com/repository/npm-local/',
            "    base:\n"
            "      kind: upstream-tarball\n"
            "      url: https://registry.npmjs.org/bufferutil/-/bufferutil-4.2.0.tgz\n"
            "    registry: https://group.example.com/repository/npm-local/",
        )
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        self.assertEqual(self.problems(), [])

    def test_the_generated_npm_route_is_a_baseline(self) -> None:
        stat = STAT + 'npm:\n  name: "@demo/demo"\n  version: 1.0.0\n'
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        self.assertEqual(self.problems(), [])

    def test_the_generated_npm_route_on_the_group_fails(self) -> None:
        stat = STAT + (
            'npm:\n  name: "@demo/demo"\n  version: 1.0.0\n'
            "  registry: https://group.example.com/repository/npm-group\n"
        )
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("npm.registry", problems[0])
        self.assertIn("dist.integrity", problems[0])

    def test_a_publish_target_that_disagrees_with_the_wiring_fails(self) -> None:
        stat = STAT.replace(
            "registry: https://group.example.com/repository/npm-local/",
            "registry: https://registry.npmjs.org/",
        )
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("mirrors.yml", problems[0])


class AllowRuleTests(LintTests):
    """An exemption is allowed, an unexplained one is not."""

    def test_an_allow_entry_with_a_reason_exempts_the_url(self) -> None:
        stat = STAT + (
            "mirrors:\n"
            "  allow:\n"
            "    - host: registry.npmjs.org\n"
            "      reason: pins a specific upstream release that the group does not carry\n"
        )
        self.repo.recipe(
            stat=stat,
            build="npm install --registry https://registry.npmjs.org\n",
            test="echo test\n",
        )
        self.assertEqual(self.problems(), [])

    def test_an_allow_entry_without_a_reason_fails(self) -> None:
        stat = STAT + "mirrors:\n  allow:\n    - host: registry.npmjs.org\n"
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("without a reason", problems[0])

    def test_an_empty_allow_entry_fails(self) -> None:
        stat = STAT + "mirrors:\n  allow:\n    - reason: no host\n"
        self.repo.recipe(stat=stat, build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("without a url or host", problems[0])


class TemplateRuleTests(LintTests):
    def test_a_template_naming_a_registry_fails(self) -> None:
        self.repo.write(
            ".github/templates/action.template.yml",
            "run: npm install --registry https://registry.npmjs.org\n",
        )
        self.repo.recipe(build="echo build\n", test="echo test\n")
        problems = self.problems()
        self.assertEqual(len(problems), 1)
        self.assertIn("action.template.yml", problems[0])
        self.assertIn("mirror.npm", problems[0])

    def test_the_placeholder_form_passes(self) -> None:
        self.repo.write(
            ".github/templates/action.template.yml",
            "run: npm install --registry {{mirror.npm.dependencies}}\n",
        )
        self.repo.recipe(build="echo build\n", test="echo test\n")
        self.assertEqual(self.problems(), [])


class HelperTests(unittest.TestCase):
    def test_live_lines_skips_comment_lines(self) -> None:
        text = "# a whole-line comment\nnpm install\n   # indented comment\nnpm pack\n"
        self.assertEqual([line for _, line in cm.live_lines(text)], ["npm install", "npm pack"])

    def test_live_lines_strips_a_trailing_comment(self) -> None:
        text = "npm install # uses .npmrc\n"
        self.assertEqual(list(cm.live_lines(text)), [(1, "npm install ")])

    def test_urls_keep_their_line_numbers(self) -> None:
        text = "echo one\ncurl https://example.com/a\ncurl https://example.com/b.\n"
        self.assertEqual(
            cm.urls_in(text),
            [(2, "https://example.com/a"), (3, "https://example.com/b")],
        )

    def test_registry_hosts_names_the_three_roles(self) -> None:
        mirror = mo.load(REPO_ROOT, environ={})
        hosts = cm.registry_hosts(mirror)
        self.assertIn("registry.npmjs.org", hosts)
        self.assertIn("forgestash.artifact.yuantu.ac.cn", hosts)


if __name__ == "__main__":
    unittest.main()
