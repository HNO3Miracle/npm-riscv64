#!/usr/bin/env python3
"""npm dependency wiring: what the build installs from, and what it must not.

The single source is ``mirrors.yml`` at the repository root (``.dsh/plan.md`` D43):

* ``ecosystems.npm.dependencies`` - the registry ``npm install`` uses while a recipe is
  fetched, built or tested. The group repository proxies upstream npm *and* serves our
  own publishes, so a recipe that needs something only we ship can find it here.
* ``ecosystems.npm.baseline`` - the upstream registry our published tarball is based on.
  This one must stay public: we republish under upstream's own name and version, so a
  group resolves that name@version to *our* modified tarball, and the group reports no
  ``dist.integrity`` for the versions it serves itself (measured 2026-12-02, refined
  2026-12-03: proxied versions keep npmjs's integrity, the group's own copies - ours and
  its repackes - carry none, and a repack that dropped files is indistinguishable from
  an intact one without it, see check_registry_holes.py) - reading from it would hand back the
  wrong tree with the checksum check silently skipped. There is deliberately no
  environment override for it: moving the baseline is a reviewed configuration change.
* ``ecosystems.npm.publish`` - where recipes publish. Recorded here so the renderer can
  assert that ``.stat`` and this file agree on one value instead of two drifting copies.

Everything except npm keeps its upstream (cargo, rustup, apt, container images, git
clones). ``out_of_scope`` lists those hosts so the wiring check can tell "deliberately
not wired" from "somebody forgot" - an allowlist of exceptions to bypass would defeat
the point of the check.

Usage::

    mirrors.py --show           # print the resolved wiring (human readable)
    mirrors.py --show --json    # the same as JSON, for scripting
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

#: The one file that says where npm packages come from.
MIRRORS_FILE = "mirrors.yml"

#: Ecosystems whose wiring is implemented. Anything else declared in `ecosystems` is
#: reported as unwired, never silently treated as configured.
SUPPORTED_ECOSYSTEMS = ("npm",)

#: Environment variable that redirects *dependency* installs (rehearsals, a mirror swap,
#: or a one-off pointer back at the public registry). Baseline is not overridable.
ENV_DEPENDENCIES_OVERRIDE = "RUYI_MIRROR_NPM"

#: Container variables the renderer hands to every `docker run`. The names live here so
#: the renderer, the checker and the documentation cannot drift apart.
ENV_NPM_DEPENDENCIES = "RUYI_NPM_DEPENDENCIES"
ENV_NPM_BASELINE = "RUYI_NPM_BASELINE"
ENV_NPM_PUBLISH = "RUYI_NPM_PUBLISH"

#: npm's own knob, set as well so tools that never look at a config file still follow.
ENV_NPM_REGISTRY = "npm_config_registry"

#: Where the renderer writes the generated `.npmrc` (container path; the workspace is
#: mounted at /w and containers run with HOME=/w/.container-home).
NPMRC_PATH_IN_CONTAINER = "/w/.container-home/.npmrc"

AUTH_KINDS = ("none", "token", "basic")
DEFAULT_AUTH = "none"

NPM_KEYS = ("dependencies", "baseline", "publish")


class MirrorsError(Exception):
    """Raised when mirrors.yml is missing or says something unusable."""


def normalize_url(value: str, where: str) -> str:
    """Return the canonical form of a registry URL.

    No trailing slash: that is the storage form. The npm-facing form adds one back at
    the point of use (``render.normalize_registry``), because npm derives the credential
    key from the URL and drops the last segment without it.
    """
    text = str(value).strip()
    if not text:
        raise MirrorsError(f"{where} is empty")
    if not text.startswith(("http://", "https://")):
        raise MirrorsError(f"{where} must be an http(s) URL, got '{text}'")
    return text.rstrip("/")


def host_of(url: str) -> str:
    """Host part of a URL, without scheme, credentials, port or path."""
    text = str(url).strip()
    for scheme in ("https://", "http://"):
        if text.startswith(scheme):
            text = text[len(scheme):]
            break
    text = text.split("/", 1)[0]
    return text.split("@")[-1].split(":")[0].lower()


def host_matches(url: str, host: str) -> bool:
    """Whether ``url`` points at ``host`` (a bare hostname or a full URL)."""
    return host_of(url) == host_of(host)


def host_from_pattern(value: str) -> str:
    """Turn an ``out_of_scope`` entry into a bare host.

    Entries are written as hostnames (``crates.io``); a full URL is accepted too, so a
    list copied from a log still works.
    """
    text = str(value).strip()
    if not text:
        raise MirrorsError("out_of_scope entries must be non-empty host names")
    if "://" in text:
        return host_of(text)
    return text.split("/", 1)[0].split("@")[-1].split(":")[0].lower()


def nerf_dart(url: str) -> str:
    """The credential key npm derives from a registry URL, with the scheme removed.

    npm looks credentials up by the registry it talks to, path included, and treats the
    URL as a file when it has no trailing slash, dropping the last segment. ``//host``
    and ``//host/repository/name/`` are therefore different keys for different requests.
    ``scripts/auth_function.sh`` writes the same key for the publish step; the two are
    cross-checked by a test so the copies cannot drift.
    """
    text = str(url).strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("?", 1)[0]
    dart = "//" + text
    return dart if dart.endswith("/") else dart + "/"


@dataclass(frozen=True)
class NpmWiring:
    """The three npm registries a build can touch, plus how it authenticates."""

    dependencies: str
    baseline: str
    publish: str
    auth: str = DEFAULT_AUTH
    token_env: str = ""

    def container_env(self, publish_registry: str) -> dict[str, str]:
        """Variables every container run gets, so a snippet never hardcodes a registry."""
        return {
            ENV_NPM_DEPENDENCIES: self.dependencies,
            ENV_NPM_BASELINE: self.baseline,
            ENV_NPM_PUBLISH: publish_registry,
            ENV_NPM_REGISTRY: self.dependencies,
        }

    def npmrc(self) -> str:
        """The `.npmrc` body for dependency installs.

        The credential line is appended by the action, from the variable this file names:
        ``<dart>:_authToken=${VAR}`` (or ``:_auth`` for basic), where npm expands the
        variable itself. Same shape as ``scripts/auth_function.sh`` writes for publishing,
        and a test pins the two against each other.
        """
        return f"registry={self.dependencies}\n"

    @property
    def needs_credential(self) -> bool:
        return self.auth != DEFAULT_AUTH and bool(self.token_env)

    @property
    def auth_field(self) -> str:
        """The `.npmrc` key npm reads, without the ``:`` that separates it from the dart."""
        return "_auth" if self.auth == "basic" else "_authToken"


@dataclass(frozen=True)
class MirrorConfig:
    """Everything ``mirrors.yml`` says, resolved."""

    npm: NpmWiring
    out_of_scope: tuple[str, ...]
    unwired: tuple[str, ...] = ()
    path: Path | None = None
    source: str = MIRRORS_FILE

    def out_of_scope_hosts(self) -> tuple[str, ...]:
        return tuple(host_from_pattern(entry) for entry in self.out_of_scope)

    def is_out_of_scope(self, url: str) -> bool:
        """Whether ``url`` belongs to an ecosystem this plan deliberately does not wire."""
        return any(host_matches(url, host) for host in self.out_of_scope_hosts())


def locate(root: Path) -> Path | None:
    """Find ``mirrors.yml`` for ``root``.

    ``root`` is usually the ``packages/`` directory (that is what the renderer and the
    change detector take), while the wiring describes the project and lives one level up
    at the repository root. Both are searched, nearest first, so a checkout works
    wherever a caller starts from.
    """
    root = Path(root)
    for candidate in (root, root.parent):
        path = candidate / MIRRORS_FILE
        if path.is_file():
            return path
    return None


def _require_mapping(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        raise MirrorsError(f"{where} must be a mapping")
    return value


def load(root: Path, environ: dict[str, str] | None = None) -> MirrorConfig:
    """Read and validate ``<root>/mirrors.yml``.

    ``environ`` defaults to ``os.environ``; only the dependency registry honours an
    override (``RUYI_MIRROR_NPM``), never the baseline.
    """
    import yaml

    root = Path(root)
    path = locate(root)
    if path is None:
        searched = ", ".join(str(candidate / MIRRORS_FILE) for candidate in (root, root.parent))
        raise MirrorsError(
            f"{MIRRORS_FILE} is missing (looked at {searched}): the build reads npm "
            "dependencies from it, and guessing a registry is not allowed "
            "(see .dsh/plan.md D43)"
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise MirrorsError(f"cannot parse {path}: {exc}") from exc
    data = _require_mapping(data, MIRRORS_FILE)

    ecosystems = _require_mapping(data.get("ecosystems"), f"{MIRRORS_FILE}: ecosystems")
    if "npm" not in ecosystems:
        raise MirrorsError(
            f"{MIRRORS_FILE}: ecosystems.npm is required (dependencies, baseline, publish)"
        )
    npm = _require_mapping(ecosystems.get("npm"), f"{MIRRORS_FILE}: ecosystems.npm")

    values: dict[str, str] = {}
    for key in NPM_KEYS:
        if key not in npm:
            raise MirrorsError(f"{MIRRORS_FILE}: ecosystems.npm.{key} is required")
        values[key] = normalize_url(npm[key], f"{MIRRORS_FILE}: ecosystems.npm.{key}")

    auth = str(npm.get("auth") or DEFAULT_AUTH).strip().lower()
    if auth not in AUTH_KINDS:
        raise MirrorsError(
            f"{MIRRORS_FILE}: ecosystems.npm.auth '{auth}' is not one of {AUTH_KINDS}"
        )
    token_env = str(npm.get("token_env") or "").strip()
    if auth != "none" and not token_env:
        raise MirrorsError(
            f"{MIRRORS_FILE}: ecosystems.npm.auth={auth} needs ecosystems.npm.token_env "
            "(the credential is read from the environment, never written here)"
        )
    if auth == "none" and token_env:
        raise MirrorsError(
            f"{MIRRORS_FILE}: ecosystems.npm.token_env is set while auth is none; "
            "either wire the credential or drop the variable name"
        )

    unwired = tuple(
        str(name)
        for name in ecosystems
        if str(name) not in SUPPORTED_ECOSYSTEMS
    )

    raw_out_of_scope = data.get("out_of_scope")
    if not isinstance(raw_out_of_scope, list) or not raw_out_of_scope:
        raise MirrorsError(
            f"{MIRRORS_FILE}: out_of_scope must be a non-empty list of hosts this plan "
            "does not wire (cargo, rustup, apt, container images, git)"
        )
    out_of_scope = tuple(host_from_pattern(entry) for entry in raw_out_of_scope)

    environment = os.environ if environ is None else environ
    override = str(environment.get(ENV_DEPENDENCIES_OVERRIDE) or "").strip()
    dependencies = (
        normalize_url(override, f"${ENV_DEPENDENCIES_OVERRIDE}")
        if override
        else values["dependencies"]
    )

    return MirrorConfig(
        npm=NpmWiring(
            dependencies=dependencies,
            baseline=values["baseline"],
            publish=values["publish"],
            auth=auth,
            token_env=token_env,
        ),
        out_of_scope=out_of_scope,
        unwired=unwired,
        path=path,
    )


def publish_mismatch(config: MirrorConfig, registry: str) -> str | None:
    """Why ``registry`` disagrees with ``ecosystems.npm.publish``, or ``None``.

    Publishing targets are declared per recipe in ``.stat``; this file is the one place
    that knows where this project publishes, so a recipe pointing elsewhere is a
    mistake worth failing on rather than a second source of truth.
    """
    if not registry:
        return None
    expected = normalize_url(config.npm.publish, "mirrors.yml: npm.publish")
    actual = normalize_url(registry, ".stat npm_publish[].registry")
    if actual != expected:
        return (
            f"publishes to {actual}, but {MIRRORS_FILE} says {expected} "
            "(one project publishes to one repository; update both if this is deliberate)"
        )
    return None


def describe(config: MirrorConfig) -> list[str]:
    """Human-readable wiring, printed by the workflow so a run can be audited."""
    lines = [
        f"npm dependencies : {config.npm.dependencies}",
        f"npm baseline     : {config.npm.baseline} (fixed: the upstream release)",
        f"npm publish      : {config.npm.publish} ({config.npm.auth})",
        f"out of scope     : {', '.join(config.out_of_scope_hosts())}",
    ]
    if config.unwired:
        lines.append(
            "declared but not wired: " + ", ".join(config.unwired)
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="print the npm dependency wiring from mirrors.yml",
    )
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--show", action="store_true", help="print the wiring")
    parser.add_argument("--json", action="store_true", help="print as JSON")
    args = parser.parse_args(argv)

    try:
        config = load(Path(args.root).resolve())
    except MirrorsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(
            json.dumps(
                {
                    "npm": {
                        "dependencies": config.npm.dependencies,
                        "baseline": config.npm.baseline,
                        "publish": config.npm.publish,
                        "auth": config.npm.auth,
                        "token_env": config.npm.token_env,
                    },
                    "out_of_scope": list(config.out_of_scope_hosts()),
                    "unwired": list(config.unwired),
                },
                indent=1,
            )
        )
        return 0
    for line in describe(config):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
