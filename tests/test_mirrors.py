"""Checks for the npm dependency wiring reader (scripts/mirrors.py).

What these tests protect (.dsh/plan.md D43):

* the dependency registry is configurable, the baseline is not - pointing the baseline
  at the group would fetch our own republished tarball and the group reports no
  dist.integrity, so the checksum would be skipped rather than fail;
* a missing or misspelled file is an error, never a silent fall back to the public
  registry;
* an ecosystem nobody wired is reported, not quietly treated as configured.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import mirrors as mo  # noqa: E402

GOOD = """\
ecosystems:
  npm:
    dependencies: https://group.example.com/repository/npm-group
    baseline: https://registry.npmjs.org
    publish: https://group.example.com/repository/npm-local
    auth: none
    token_env: ""
out_of_scope:
  - crates.io
  - deb.debian.org
"""


class LoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def write(self, text: str) -> Path:
        path = self.root / mo.MIRRORS_FILE
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return path

    def test_repository_file_is_valid_and_wired_to_the_group(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        self.assertEqual(
            config.npm.dependencies,
            "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-group",
        )
        self.assertEqual(config.npm.baseline, "https://registry.npmjs.org")
        self.assertEqual(
            config.npm.publish,
            "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-local",
        )
        self.assertEqual(config.npm.auth, "none")
        self.assertEqual(config.unwired, ())
        # The ecosystems this plan deliberately leaves alone have to be listed, so the
        # wiring check can tell "not wired" from "forgotten".
        hosts = config.out_of_scope_hosts()
        for host in ("crates.io", "static.rust-lang.org", "sh.rustup.rs", "deb.debian.org"):
            self.assertIn(host, hosts)

    def test_missing_file_names_the_path(self) -> None:
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn(mo.MIRRORS_FILE, str(raised.exception))
        self.assertIn(str(self.root), str(raised.exception))

    def test_npm_section_is_required(self) -> None:
        self.write(GOOD.replace("  npm:", "  npn:"))
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("ecosystems.npm is required", str(raised.exception))

    def test_each_npm_key_is_required(self) -> None:
        for key in mo.NPM_KEYS:
            with self.subTest(key=key):
                broken = "\n".join(
                    line
                    for line in GOOD.splitlines()
                    if not line.strip().startswith(f"{key}:")
                )
                self.write(broken)
                with self.assertRaises(mo.MirrorsError) as raised:
                    mo.load(self.root, environ={})
                self.assertIn(key, str(raised.exception))

    def test_non_http_url_is_rejected(self) -> None:
        self.write(GOOD.replace("https://registry.npmjs.org", "file:///tmp/registry"))
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("http(s)", str(raised.exception))

    def test_trailing_slash_is_normalized_away(self) -> None:
        self.write(GOOD.replace("npm-group\n", "npm-group/\n"))
        config = mo.load(self.root, environ={})
        self.assertFalse(config.npm.dependencies.endswith("/"))

    def test_out_of_scope_must_be_a_non_empty_list(self) -> None:
        self.write(GOOD.split("out_of_scope:")[0] + "out_of_scope: []\n")
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("out_of_scope", str(raised.exception))


class OverrideTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        (self.root / mo.MIRRORS_FILE).write_text(textwrap.dedent(GOOD), encoding="utf-8")

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_override_moves_dependencies_only(self) -> None:
        config = mo.load(
            self.root, environ={mo.ENV_DEPENDENCIES_OVERRIDE: "https://registry.npmjs.org"}
        )
        self.assertEqual(config.npm.dependencies, "https://registry.npmjs.org")
        # The point of the asymmetry: a rehearsal may point installs at the public
        # registry, and the baseline stays exactly where the configuration says.
        self.assertEqual(config.npm.baseline, "https://registry.npmjs.org")
        self.assertEqual(config.npm.publish, "https://group.example.com/repository/npm-local")

    def test_baseline_ignores_the_override(self) -> None:
        # Even when the override names the group, the baseline keeps its configured
        # value: there is no path from an environment variable to "fetch the baseline
        # from the group", which is the trap the measured evidence is about.
        config = mo.load(
            self.root,
            environ={mo.ENV_DEPENDENCIES_OVERRIDE: "https://group.example.com/repository/npm-group"},
        )
        self.assertNotEqual(config.npm.baseline, config.npm.dependencies)
        self.assertEqual(config.npm.baseline, "https://registry.npmjs.org")

    def test_override_is_normalized(self) -> None:
        config = mo.load(
            self.root, environ={mo.ENV_DEPENDENCIES_OVERRIDE: " https://mirror.example.com/npm/ "}
        )
        self.assertEqual(config.npm.dependencies, "https://mirror.example.com/npm")


class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def write(self, text: str) -> None:
        (self.root / mo.MIRRORS_FILE).write_text(textwrap.dedent(text), encoding="utf-8")

    def test_credential_auth_needs_the_variable_name(self) -> None:
        self.write(GOOD.replace("auth: none", "auth: token"))
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("token_env", str(raised.exception))

    def test_token_env_without_auth_is_a_mistake(self) -> None:
        self.write(GOOD.replace('token_env: ""', "token_env: NPM_READ_TOKEN"))
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("auth", str(raised.exception))

    def test_unsupported_auth_kind_is_rejected(self) -> None:
        self.write(GOOD.replace("auth: none", "auth: bearer"))
        with self.assertRaises(mo.MirrorsError) as raised:
            mo.load(self.root, environ={})
        self.assertIn("bearer", str(raised.exception))

    def test_a_wired_credential_is_kept(self) -> None:
        self.write(GOOD.replace("auth: none", "auth: basic").replace('token_env: ""', "token_env: NPM_READ_TOKEN"))
        config = mo.load(self.root, environ={})
        self.assertEqual(config.npm.auth, "basic")
        self.assertEqual(config.npm.token_env, "NPM_READ_TOKEN")


class ExtensibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_unwired_ecosystems_are_reported_not_hidden(self) -> None:
        # A cargo section somebody adds ahead of implementation must not look wired: it
        # is parsed, kept, and reported as declared-but-unwired by --show.
        body = textwrap.dedent(
            """\
            ecosystems:
              npm:
                dependencies: https://group.example.com/repository/npm-group
                baseline: https://registry.npmjs.org
                publish: https://group.example.com/repository/npm-local
                auth: none
                token_env: ""
              cargo:
                read: https://group.example.com/repository/cargo-group
            out_of_scope:
              - crates.io
            """
        )
        (self.root / mo.MIRRORS_FILE).write_text(body, encoding="utf-8")
        config = mo.load(self.root, environ={})
        self.assertEqual(config.unwired, ("cargo",))
        self.assertIn("declared but not wired", "\n".join(mo.describe(config)))


class HelperTests(unittest.TestCase):
    def test_host_of_strips_scheme_port_path_and_credentials(self) -> None:
        self.assertEqual(mo.host_of("https://user:pw@Host.example.com:8080/a/b"), "host.example.com")

    def test_pattern_accepts_a_bare_host_or_a_url(self) -> None:
        self.assertEqual(mo.host_from_pattern("crates.io"), "crates.io")
        self.assertEqual(
            mo.host_from_pattern("https://static.crates.io/crates/x"), "static.crates.io"
        )

    def test_out_of_scope_membership(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        self.assertTrue(config.is_out_of_scope("https://deb.debian.org/debian/dists/trixie/Release"))
        self.assertTrue(config.is_out_of_scope("https://github.com/example/demo"))
        self.assertFalse(
            config.is_out_of_scope(
                "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-group"
            )
        )

    def test_container_env_carries_the_three_roles(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        env = config.npm.container_env("https://publish.example.com/repo/")
        self.assertEqual(env[mo.ENV_NPM_DEPENDENCIES], config.npm.dependencies)
        self.assertEqual(env[mo.ENV_NPM_BASELINE], "https://registry.npmjs.org")
        self.assertEqual(env[mo.ENV_NPM_PUBLISH], "https://publish.example.com/repo/")
        # npm's own variable points at the dependency registry, so a tool that reads no
        # config file at all still installs from the group.
        self.assertEqual(env[mo.ENV_NPM_REGISTRY], config.npm.dependencies)

    def test_npmrc_points_at_dependencies(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        self.assertEqual(
            config.npm.npmrc(),
            f"registry={config.npm.dependencies}\n",
        )


class DartCrossCheckTests(unittest.TestCase):
    """The Python and shell copies of npm's credential key must agree.

    ``scripts/auth_function.sh`` writes it for the publish step and ``mirrors.nerf_dart``
    writes it for dependency installs. Two copies of a rule that subtle (npm treats the
    URL as a file name and drops the last segment without a trailing slash) would drift,
    so the shell one is executed here and compared.
    """

    def shell_line(self, registry: str, token_env: str = "TOKEN") -> str:
        script = textwrap.dedent(
            f"""\
            set -euo pipefail
            NPM_CONFIG_USERCONFIG=$(mktemp)
            log() {{ :; }}
            source "{REPO_ROOT / "scripts/auth_function.sh"}"
            TOKEN=secret setup_auth "{registry}" TOKEN token
            cat "$NPM_CONFIG_USERCONFIG"
            """
        )
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_same_key_for_a_publish_registry(self) -> None:
        for registry in (
            "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-local/",
            "https://forgestash.artifact.yuantu.ac.cn/repository/npm-riscv-local",
            "https://registry.npmjs.org",
        ):
            with self.subTest(registry=registry):
                expected = f"{mo.nerf_dart(registry)}:_authToken=${{TOKEN}}"
                self.assertEqual(self.shell_line(registry), expected)

    def test_basic_auth_uses_the_auth_key(self) -> None:
        config = mo.MirrorConfig(
            npm=mo.NpmWiring(
                dependencies="https://h.example.com/repo/",
                baseline="https://registry.npmjs.org",
                publish="https://h.example.com/repo/",
                auth="basic",
                token_env="TOKEN",
            ),
            out_of_scope=("crates.io",),
        )
        self.assertEqual(config.npm.auth_field, "_auth")
        self.assertTrue(config.npm.needs_credential)


class PublishConsistencyTests(unittest.TestCase):
    def test_matching_registry_is_accepted(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        self.assertIsNone(mo.publish_mismatch(config, config.npm.publish))
        # A trailing slash is the npm-facing form, not a different repository.
        self.assertIsNone(mo.publish_mismatch(config, config.npm.publish + "/"))

    def test_other_registry_is_reported_with_both_values(self) -> None:
        config = mo.load(REPO_ROOT, environ={})
        problem = mo.publish_mismatch(config, "https://registry.npmjs.org")
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("registry.npmjs.org", problem)
        self.assertIn("mirrors.yml", problem)

    def test_empty_registry_is_not_a_mismatch(self) -> None:
        # A recipe that publishes nothing has nothing to compare.
        config = mo.load(REPO_ROOT, environ={})
        self.assertIsNone(mo.publish_mismatch(config, ""))


if __name__ == "__main__":
    unittest.main()
