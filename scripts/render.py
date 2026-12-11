#!/usr/bin/env python3
"""Render a recipe (``packages/<pkg>/<ver>``) into a composite action.

The renderer is the only place that knows how a recipe maps onto YAML:

* it merges the ``common`` layer with the version layer (same-named file wins),
* it turns ``.stat`` metadata into template variables,
* it generates the ``fetch`` / ``patch`` / ``publish`` snippets when the recipe
  does not provide them,
* it substitutes placeholders with correct indentation, so multi-line snippets
  stay valid YAML,
* it validates the result (YAML parse + structural checks).

Usage::

    render.py --pkg @scope/name --ver 1.2.3 --out out/action.yml
    render.py --check-all

All comments and messages are English on purpose: the repository is meant to be
read by users outside of RuyiSDK (see .dsh/plan.md, N1).
"""

from __future__ import annotations

import argparse
import glob as globmod
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_patches  # noqa: E402
import mirrors as mo  # noqa: E402
import recipe_lib as rl  # noqa: E402

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.\-]+)\s*\}\}")
CONDITION_OPEN = re.compile(r"^\s*\{\{\s*#(if|unless)\s+([A-Za-z0-9_.\-]+)\s*\}\}\s*$")
CONDITION_CLOSE = re.compile(r"^\s*\{\{\s*/(if|unless)\s*\}\}\s*$")

DEFAULT_TEMPLATE = ".github/templates/action.template.yml"
#: The hardware template (.dsh/plan.md D41): install + verify only, no docker anywhere.
#: It is rendered for every recipe that carries a `verify` snippet, and its output is
#: run on a self-hosted riscv64 runner after the build published something.
DEFAULT_PHYSICAL_TEMPLATE = ".github/templates/physical.template.yml"
#: Static shell bodies live as real files so `bash -n` can check them in L0 and the
#: renderer never has to escape a multi-line script inside a Python literal.
AUTH_FUNCTION_FILE = "auth_function.sh"
INSTALL_TEMPLATE_FILE = "install_template.sh"
PHYSICAL_TEMPLATE_FILE = "physical_template.sh"


def normalize_registry(registry: str) -> str:
    """Return the registry URL in the form npm expects.

    npm derives the key it looks credentials up by from ``new URL('.', registryURL)``
    (see @npmcli/config nerf-dart): the URL is treated as a *file* name, so a URL
    without a trailing slash makes npm drop the last path segment. Publishing to
    ``https://host/repository/npm-local`` would therefore look for credentials of
    ``//host/repository/``, never match a ``//host/repository/npm-local/:_auth``
    line, and fail with ENEEDAUTH before a single byte is sent. Ending the URL with
    a slash keeps the key and the request URL in agreement.
    """
    value = registry.strip()
    if not value:
        return value
    return value if value.endswith("/") else value + "/"
DEFAULT_ROOT = "packages"
SRC_DIR = "src"

#: The Rust target triple a cross recipe builds for. Cargo spells the linker /
#: compiler environment variables after it, and Cargo.toml-level tooling expects
#: the same spelling.
#: Rust target triple per ABI. The gnu one is what every cross recipe built before
#: variants existed; musl is a different target, not a flag on the same one - a build
#: for `...-musl` linked by the glibc cross compiler is a glibc binary under a musl
#: name, which is what the stage-5 pilot caught.
RISCV_TARGET_TRIPLE = "riscv64gc-unknown-linux-gnu"

#: Image per (toolchain, ABI). The native glibc image is also the runtime every test
#: step uses for a glibc build; a musl build tests in the musl image, because that is
#: where its loader lives (D43/V4).
IMAGES = {
    ("native", "glibc"): "npm-riscv64/toolchain:riscv64",
    ("native", "musl"): "npm-riscv64/toolchain:musl",
    ("cross", "glibc"): "npm-riscv64/toolchain:cross",
    ("cross", "musl"): "npm-riscv64/toolchain:cross-musl",
}

#: The ABI's Rust target. Only used for the cross toolchain link line and the test step.
RISCV_TARGET_TRIPLES = {
    "glibc": "riscv64gc-unknown-linux-gnu",
    "musl": "riscv64gc-unknown-linux-musl",
}

#: Where each ABI's native image is built from, for the error message of a missing image.
MUSL_TEMPLATE_DOCKERFILE = "docker/riscv64-musl.Dockerfile"


def musl_template_dockerfile() -> str:
    return MUSL_TEMPLATE_DOCKERFILE


class RenderError(Exception):
    pass


# --------------------------------------------------------------------------
# template engine
# --------------------------------------------------------------------------


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip() != ""


def apply_conditionals(text: str, variables: dict) -> str:
    """Handle ``{{#if key}}...{{/if}}`` and ``{{#unless key}}...{{/unless}}``.

    Blocks are processed by a tiny stack machine; nesting is supported. This
    keeps the five steps of the action in the template (structure stays in one
    place) while still allowing optional steps to disappear entirely.
    """
    out: list[str] = []
    stack: list[tuple[str, bool]] = []  # (kind, emitting)

    for line in text.split("\n"):
        opener = CONDITION_OPEN.match(line)
        if opener:
            kind, key = opener.group(1), opener.group(2)
            if key not in variables:
                raise RenderError(
                    f"conditional on unknown variable '{key}' "
                    "(define it or fix the template)"
                )
            value = _truthy(variables[key])
            emitting = value if kind == "if" else not value
            if stack and not stack[-1][1]:
                emitting = False
            stack.append((kind, emitting))
            continue

        closer = CONDITION_CLOSE.match(line)
        if closer:
            if not stack:
                raise RenderError(f"unexpected {closer.group(0).strip()}")
            kind, _ = stack.pop()
            if kind != closer.group(1):
                raise RenderError(
                    f"mismatched block end: opened with {kind}, "
                    f"closed with {closer.group(1)}"
                )
            continue

        if stack and not stack[-1][1]:
            continue
        out.append(line)

    if stack:
        raise RenderError(f"unclosed conditional block: {stack[-1][0]}")
    return "\n".join(out)


def substitute(text: str, variables: dict) -> tuple[str, set[str], set[str]]:
    """Replace placeholders; re-indent continuation lines of multi-line values.

    A placeholder that expands to several lines must have every following line
    prefixed with the indentation of the line the placeholder sits on, otherwise
    the result is not valid YAML (this is the defect the old renderer had).
    """
    missing: set[str] = set()
    used: set[str] = set()
    out_lines: list[str] = []

    for line in text.split("\n"):
        if "{{" not in line:
            out_lines.append(line)
            continue

        indent = line[: len(line) - len(line.lstrip())]

        def replace(match: re.Match) -> str:
            key = match.group(1)
            # `${{ ... }}` is a GitHub expression, not one of this template's
            # placeholders: the leading `$` is what tells them apart, and a rendered
            # action has to keep expressions for GitHub to evaluate.
            if match.start() > 0 and line[match.start() - 1] == "$":
                return match.group(0)
            if key not in variables:
                missing.add(key)
                return match.group(0)
            used.add(key)
            value = variables[key]
            if isinstance(value, bool):
                value = "true" if value else "false"
            value = str(value)
            if "\n" not in value:
                return value
            head, *rest = value.split("\n")
            tail = [("" if not seg.strip() else indent + seg) for seg in rest]
            return "".join([head, *("\n" + seg for seg in tail)])

        out_lines.append(PLACEHOLDER.sub(replace, line))

    return "\n".join(out_lines), missing, used


def render_template(text: str, variables: dict, *, allow_unresolved: bool = False) -> str:
    expanded = apply_conditionals(text, variables)
    rendered, missing, _ = substitute(expanded, variables)
    if missing and not allow_unresolved:
        raise RenderError(
            "unresolved placeholders: " + ", ".join(sorted(missing))
        )
    # Optional blocks leave empty lines behind; keep the generated YAML tidy.
    return re.sub(r"\n{3,}", "\n\n", rendered)


# --------------------------------------------------------------------------
# generated snippets
# --------------------------------------------------------------------------


def _sh_single(value: str) -> str:
    """Quote a value for safe embedding in a shell single-quoted string."""
    return value.replace("'", "'\\''")


def _upstream_fn(stat: dict) -> str:
    upstream = stat.get("upstream") or {}
    if not upstream:
        return (
            "fetch_upstream() {\n"
            '  echo "  [fetch] route upstream: not configured" >&2\n'
            "  return 1\n"
            "}"
        )
    repo = _sh_single(str(upstream.get("repo", "")))
    ref = _sh_single(str(upstream.get("ref", "")))
    return f"""fetch_upstream() {{
  echo "  [fetch] route upstream: {repo}@{ref}"
  rm -rf "$SRC_DIR"
  if ! git clone --quiet --depth 1 --branch '{ref}' '{repo}' "$SRC_DIR" 2>/dev/null; then
    echo "  [fetch] shallow clone of '{ref}' failed, retrying with a full clone" >&2
    rm -rf "$SRC_DIR"
    git clone --quiet '{repo}' "$SRC_DIR" || return 1
    git -C "$SRC_DIR" checkout --quiet '{ref}' || return 1
  fi
  # Keep .git: the patch step can then use `git apply --3way` for context drift.
}}"""


def _source_fn(stat: dict) -> str:
    source = stat.get("source") or {}
    if not source:
        return (
            "fetch_source() {\n"
            '  echo "  [fetch] route source: not configured" >&2\n'
            "  return 1\n"
            "}"
        )
    url = _sh_single(str(source.get("url", "")))
    sha = _sh_single(str(source.get("sha256", "")))
    return f"""fetch_source() {{
  echo "  [fetch] route source: {url}"
  local tgz="$TMP_DIR/source-archive.tar.gz"
  curl -fsSL '{url}' -o "$tgz" || return 1
  if [ -n '{sha}' ]; then
    if ! echo '{sha}  '"$tgz" | sha256sum -c - >/dev/null 2>&1; then
      echo "  [fetch] sha256 mismatch for {url}" >&2
      return 1
    fi
  fi
  rm -rf "$SRC_DIR"
  mkdir -p "$SRC_DIR"
  tar xzf "$tgz" -C "$SRC_DIR" --strip-components=1 || return 1
}}"""


def _npm_fn(stat: dict) -> str:
    npm = stat.get("npm") or {}
    if not npm:
        return (
            "fetch_npm() {\n"
            '  echo "  [fetch] route npm: not configured" >&2\n'
            "  return 1\n"
            "}"
        )
    name = _sh_single(str(npm.get("name", "")))
    version = _sh_single(str(npm.get("version", "")))
    # The baseline is upstream's own release, never the group: in a group the same
    # name@version is the tarball this project publishes, and the group reports no
    # dist.integrity, so the checksum below would be skipped rather than fail
    # (mirrors.yml, .dsh/plan.md D43, measured 2026-12-02). A recipe may pin its own
    # registry, which is the one case where a literal URL belongs here.
    pinned = str(npm.get("registry") or "").strip()
    if pinned:
        registry_line = f"  local registry={_sh_single(pinned)}"
    else:
        registry_line = (
            '  local registry="${RUYI_NPM_BASELINE:?npm baseline registry is not set; '
            'it comes from mirrors.yml}"'
        )
    return f"""fetch_npm() {{
  {registry_line}
  echo "  [fetch] route npm: {name}@{version} from $registry"
  local encoded tarball integrity tgz="$TMP_DIR/npm-package.tgz"
  encoded=$(printf '%s' '{name}' | sed 's|/|%2F|g')
  # Resolve dist.tarball through the registry metadata API; never build URLs by hand.
  local meta
  meta=$(curl -fsSL "${{registry%/}}/$encoded") || return 1
  tarball=$(printf '%s' "$meta" | jq -r --arg v '{version}' '.versions[$v].dist.tarball // empty')
  if [ -z "$tarball" ]; then
    echo "  [fetch] version {version} is not published on $registry" >&2
    return 1
  fi
  curl -fsSL "$tarball" -o "$tgz" || return 1
  integrity=$(printf '%s' "$meta" | jq -r --arg v '{version}' '.versions[$v].dist.integrity // empty')
  case "$integrity" in
    sha512-*)
      local expected actual
      expected=$(printf '%s' "${{integrity#sha512-}}" | base64 -d | od -An -v -tx1 | tr -d ' \\n')
      actual=$(sha512sum "$tgz" | cut -d' ' -f1)
      if [ "$expected" != "$actual" ]; then
        echo "  [fetch] registry integrity mismatch for $tarball" >&2
        return 1
      fi
      ;;
  esac
  rm -rf "$SRC_DIR"
  mkdir -p "$SRC_DIR"
  tar xzf "$tgz" -C "$SRC_DIR" --strip-components=1 || return 1
  echo "  [fetch] note: registry tarballs may not contain buildable sources"
}}"""


def generate_fetch(stat: dict) -> str:
    routes = [
        ("upstream", bool(stat.get("upstream"))),
        ("source", bool(stat.get("source"))),
        ("npm", bool(stat.get("npm"))),
    ]
    attempted = [name for name, present in routes if present]
    return f"""set -euo pipefail

SRC_DIR="${{SRC_DIR:-{SRC_DIR}}}"
TMP_DIR="${{TMP_DIR:-.fetch-tmp}}"
mkdir -p "$TMP_DIR"
echo "[fetch] resolved source routes: {' '.join(attempted)}"

{_upstream_fn(stat)}

{_source_fn(stat)}

{_npm_fn(stat)}

# Highest priority wins: upstream > source > npm. A route only falls through
# when it actually fails, so a broken mirror never blocks a good upstream.
if fetch_upstream; then
  :
elif fetch_source; then
  :
elif fetch_npm; then
  :
else
  echo "ERROR: every source route failed ({', '.join(attempted) or 'none configured'})" >&2
  exit 1
fi

echo "[fetch] source tree ready at $SRC_DIR ($(ls -A "$SRC_DIR" | wc -l) entries)\""""


def generate_patch(patches: list[Path], recipe_dir: str) -> str:
    lines = [
        "set -euo pipefail",
        "",
        'REPO_ROOT="$(pwd)"',
        f'RECIPE_DIR="$REPO_ROOT/{recipe_dir}"',
        f'cd "${{SRC_DIR:-{SRC_DIR}}}"',
        "",
        "# Patches apply in order: the common layer first, the version layer after.",
    ]
    for patch in patches:
        rel = patch.name
        lines.append(f'PATCH="$RECIPE_DIR/patches/{rel}"')
        lines.append('echo "[patch] applying $PATCH"')
        lines.append(
            'if [ -d .git ]; then\n'
            '  git apply -p1 --3way "$PATCH" || { echo "ERROR: patch failed: $PATCH" >&2; exit 1; }\n'
            "else\n"
            '  git apply -p1 "$PATCH" || { echo "ERROR: patch failed: $PATCH" >&2; exit 1; }\n'
            "fi"
        )
    lines.append("")
    lines.append(f'echo "[patch] applied {len(patches)} patch(es)"')
    return "\n".join(lines)


MANIFEST_HELPER = "manifest.mjs"
PUBLISH_TEMPLATE_FILE = "publish_template.sh"


def manifest_helper_source() -> str:
    """The publish helper, read from its own file (see scripts/publish_manifest.mjs)."""
    return _sibling(PUBLISH_TEMPLATE_FILE.replace("template.sh", "manifest.mjs"))


def auth_function_source() -> str:
    """setup_auth, shared by the publish step and the hardware step (scripts/auth_function.sh)."""
    return _sibling(AUTH_FUNCTION_FILE)


def install_template_source() -> str:
    """The generated install step (scripts/install_template.sh)."""
    return _sibling(INSTALL_TEMPLATE_FILE)


def physical_template_source() -> str:
    """The hardware wrapper (scripts/physical_template.sh)."""
    return _sibling(PHYSICAL_TEMPLATE_FILE)


def publish_template_source() -> str:
    """The publish script template, read from its own file (scripts/publish_template.sh).

    Keeping it as a real file means `bash -n` can check it in L0, and the renderer
    never has to escape a multi-line shell script inside a Python literal.
    """
    return _sibling(PUBLISH_TEMPLATE_FILE)


def _sibling(name: str) -> str:
    path = Path(__file__).with_name(name)
    if not path.is_file():
        raise RenderError(f"missing {path}")
    return path.read_text(encoding="utf-8")


def _resolve_recipe_text(recipe_dir: Path | str, rel: str, entry: dict, spec: dict) -> str:
    """Substitute the placeholders a template file (manifest/readme) may use."""
    path = Path(recipe_dir) / rel
    if not path.is_file():
        raise RenderError(f"template not found: {path}")
    text = path.read_text(encoding="utf-8")
    values = {
        "name": str(spec.get("name") or ""),
        "version": str(spec.get("version") or ""),
        "registry": str(spec.get("registry") or ""),
        "os": str(entry.get("os") or ""),
        "cpu": str(entry.get("cpu") or ""),
        "libc": str(entry.get("libc") or ""),
        "main": str(entry.get("main") or ""),
    }
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = sorted(set(PLACEHOLDER.findall(text)))
    if leftover:
        raise RenderError(
            f"{path} has placeholders this renderer does not fill: {', '.join(leftover)}"
        )
    return text


def _publish_spec(entry: dict, entries: list[dict], recipe_dir: Path | str) -> dict:
    """Resolve one npm_publish entry into the JSON the publish step consumes."""
    spec: dict = {
        "name": str(entry.get("name") or ""),
        "version": str(entry.get("version") or ""),
        "registry": normalize_registry(
            str(entry.get("registry") or "https://registry.npmjs.org")
        ),
        "dir": str(entry.get("dir") or "."),
        "kind": rl.publish_kind(entry),
    }
    if entry.get("manifest_shape") is not None:
        spec["manifest"] = str(entry.get("manifest_shape") or "generated")
    else:
        spec["manifest"] = "generated" if entry.get("generate_manifest") else "upstream"

    for field in ("os", "cpu", "libc", "main"):
        value = entry.get(field)
        if value:
            spec[field] = str(value)
    engines = entry.get("engines")
    if engines:
        spec["engines"] = engines if isinstance(engines, dict) else {"node": str(engines)}

    if spec["kind"] == "upstream-tarball":
        base = entry.get("base") or {}
        spec["base"] = {
            "url": str(base.get("url") or ""),
            "integrity": str(base.get("integrity") or ""),
        }
        spec["overlay"] = [str(item) for item in (entry.get("overlay") or [])]
        spec["allow_overwrite"] = bool(entry.get("allow_overwrite"))

    optional: dict[str, str] = {}
    # Explicit alias specs first: an alias name is one npm never resolves from a registry,
    # and its spec points at a (name, version) pair this recipe publishes (CX10). The
    # upstream wrapper addresses its platform payloads this way, because the payloads are
    # versions of the same package rather than packages of their own.
    for item in entry.get("optional_dependency_specs") or []:
        if isinstance(item, dict) and item.get("name") and item.get("spec"):
            optional[str(item["name"])] = str(item["spec"])
    for dep in entry.get("optional_dependencies") or []:
        dep_name = str(dep)
        if dep_name in optional:
            continue
        for candidate in entries:
            if str(candidate.get("name")) == dep_name:
                optional[dep_name] = str(candidate.get("version") or "")
                break
    if optional:
        spec["optional"] = optional
    # Which dist-tag this publish takes. A suffixed platform version must never land on
    # `latest` (CX4), so the tag travels in the spec and reaches npm publish as --tag.
    spec["tag"] = str(entry.get("tag") or "latest")

    template = entry.get("manifest_template")
    if template:
        resolved = _resolve_recipe_text(recipe_dir, str(template), entry, spec)
        try:
            manifest = json.loads(resolved)
        except json.JSONDecodeError as exc:
            raise RenderError(f"manifest_template {template} is not valid JSON: {exc}")
        if manifest.get("name") != spec["name"]:
            raise RenderError(
                f"manifest_template {template} names {manifest.get('name')}, "
                f"the recipe publishes {spec['name']}"
            )
        if str(manifest.get("version")) != spec["version"]:
            raise RenderError(
                f"manifest_template {template} has version {manifest.get('version')}, "
                f"the recipe publishes {spec['version']}"
            )
        spec["manifest"] = "template"
        spec["manifest_json"] = manifest

    readme = entry.get("readme")
    if readme:
        spec["readme_text"] = _resolve_recipe_text(recipe_dir, str(readme), entry, spec)
    return spec


def _publish_order(entries: list[dict]) -> list[dict]:
    """Platform packages first, then topological order over ``requires``.

    Visited by (name, version), not by name: a recipe may publish several versions of one
    package - the upstream layout where a platform payload is "@demo/cli@<ver>-linux-x64"
    (CX10) - and de-duplicating by name would silently drop the second one.
    """
    by_name = {str(e.get("name")): e for e in entries if isinstance(e, dict)}
    platform_roles = {"binary", "binding"}

    def deps(entry: dict) -> list[str]:
        return [str(d) for d in (entry.get("requires") or [])]

    def ident(entry: dict) -> tuple[str, str]:
        return (str(entry.get("name")), str(entry.get("version") or ""))

    ordered: list[dict] = []
    seen: set[tuple[str, str]] = set()
    pending = sorted(
        [e for e in entries if isinstance(e, dict)],
        key=lambda e: (
            0 if e.get("role") in platform_roles else 1,
            str(e.get("name")),
            str(e.get("version") or ""),
        ),
    )

    def visit(entry: dict) -> None:
        key = ident(entry)
        if key in seen:
            return
        for dep in deps(entry):
            if dep in by_name:
                visit(by_name[dep])
        seen.add(key)
        ordered.append(entry)

    for entry in pending:
        visit(entry)
    return ordered


def generate_publish(
    stat: dict,
    target: rl.Target,
    artifact_glob: str,
    recipe_dir: Path,
    variant: str = rl.DEFAULT_VARIANT,
) -> str:
    """Generate the host-side publish step.

    ``artifact_glob`` is unused here on purpose: the build stages what it produces
    into the source tree, so publishing never moves binaries around.

    ``variant`` is the ABI this job builds. A multi-variant recipe publishes one package
    per ABI from a single `publish` step, but a build job only holds the artifacts of the
    ABI it built - the publish job merges every variant's tree afterwards (D43/A1). The
    rendered step therefore records which ABI it is running for, so a dry run in a build
    job can skip the packages that belong to the other one instead of calling them missing.

    Two kinds of publish source exist (see .dsh/plan.md D33):

    * ``source-tree`` - the directory the build produced;
    * ``upstream-tarball`` - the upstream npm package, pinned by sha512 and extended
      with the recipe's overlay, so a published package keeps upstream's structure and
      carries exactly one riscv64 increment.
    """
    entries = _publish_order(
        [e for e in (stat.get("npm_publish") or []) if isinstance(e, dict)]
    )
    # Template files are read from the recipe itself (an absolute path): the render
    # command runs from whatever directory a caller chose, and the recipe directory
    # above is the repo-relative one that goes into the shell script.
    specs = [_publish_spec(entry, entries, target.path) for entry in entries]

    auth_lines: list[str] = []
    seen_auth: set[tuple[str, str, str]] = set()
    for entry in entries:
        registry = normalize_registry(
            str(entry.get("registry") or "https://registry.npmjs.org")
        )
        token_env = str(entry.get("token_env") or "")
        auth_kind = str(entry.get("auth") or rl.PUBLISH_AUTH_TOKEN)
        key = (registry, token_env, auth_kind)
        if key in seen_auth:
            continue
        seen_auth.add(key)
        auth_lines.append(f'setup_auth "{registry}" "{token_env}" "{auth_kind}"')

    spec_blocks: list[str] = []
    for spec in specs:
        body = json.dumps(spec, indent=2, ensure_ascii=False, sort_keys=True)
        spec_blocks.append("publish_pkg <<'PUBLISH_SPEC'\n" + body + "\nPUBLISH_SPEC")

    template = publish_template_source()
    template = template.replace("@@AUTH_FN@@", auth_function_source().rstrip("\n"))
    template = template.replace("@@AUTH@@", "\n".join(auth_lines))
    template = template.replace("@@SPECS@@", "\n\n".join(spec_blocks))
    template = template.replace("@@IDENT@@", str(target.ident))
    template = template.replace("@@RUN_ABI@@", str(variant))
    return template


def generate_install(target: rl.Target, variables: dict) -> str:
    """Generate the hardware install step (scripts/install_template.sh).

    Installing a published package from the registry a consumer reads is the same
    procedure for every recipe: pack it, prove the bytes are the ones the pipeline
    published, then let npm resolve the rest. What differs per recipe is only *what*
    proves it runs, and that is the recipe's own `verify` snippet.
    """
    template = install_template_source()
    template = template.replace("@@NAME@@", str(variables.get("pkg.name") or target.pkg))
    template = template.replace("@@VERSION@@", str(variables.get("pkg.version") or target.ver))
    template = template.replace(
        "@@SOURCE@@",
        str(variables.get("physical.source") or rl.DEFAULT_PHYSICAL_SOURCE),
    )
    return template


def generate_physical(target: rl.Target, variables: dict) -> str:
    """Generate the hardware wrapper (scripts/physical_template.sh).

    The wrapper owns what is the same for every recipe on hardware: the isolated
    directory, the environment gates, the hardware facts and the report. The recipe's
    `verify` snippet owns the assertions that only its artifact can satisfy.
    """
    template = physical_template_source()
    registry = normalize_registry(str(variables.get("physical.registry") or ""))
    auth_kind = str(variables.get("physical.auth") or rl.PHYSICAL_AUTH_NONE)
    token_env = str(variables.get("physical.token_env") or "")
    source = str(variables.get("physical.source") or rl.DEFAULT_PHYSICAL_SOURCE)

    if auth_kind == rl.PHYSICAL_AUTH_NONE:
        auth_lines = [
            "# physical.auth is \"none\": the read registry is open, so no credential is",
            "# written. A read credential is never inherited from the publish side.",
        ]
    else:
        auth_lines = [
            f'setup_auth "$PHYSICAL_REGISTRY" "{token_env}" "{auth_kind}"',
        ]

    template = template.replace("@@AUTH_FN@@", auth_function_source().rstrip("\n"))
    template = template.replace("@@AUTH@@", "\n".join(auth_lines))
    template = template.replace("@@IDENT@@", str(target.ident))
    template = template.replace("@@NAME@@", str(variables.get("pkg.name") or target.pkg))
    template = template.replace("@@VERSION@@", str(variables.get("pkg.version") or target.ver))
    template = template.replace("@@SLUG@@", target.slug_pkg)
    template = template.replace("@@REGISTRY@@", registry)
    template = template.replace("@@SOURCE@@", source)
    # Rendered here rather than exported by the workflow: a hardware run cannot check
    # something the recipe does not declare, and the action's input surface stays what
    # the workflow already controls (D43, stage 6).
    template = template.replace(
        "@@PHYSICAL_VARIANTS@@", str(variables.get("target.physical_variants") or "")
    )
    template = template.replace(
        "@@PHYSICAL_UNVERIFIED@@", str(variables.get("target.physical_unverified") or "")
    )
    return template


# --------------------------------------------------------------------------
# variables
# --------------------------------------------------------------------------


def flatten(prefix: str, value, out: dict) -> None:
    if isinstance(value, dict):
        for key, sub in value.items():
            flatten(f"{prefix}.{key}" if prefix else str(key), sub, out)
    elif isinstance(value, list):
        # Lists are exposed through dedicated variables, not flattened.
        return
    else:
        out[prefix] = "" if value is None else value


def is_physical_template(template_name: str) -> bool:
    return template_name.endswith("physical.template.yml")


def resolve_publish_registry(stat: dict, mirror: mo.MirrorConfig | None) -> str:
    """The registry the publish step (and the test step's own installs) should use.

    Recipes declare it per entry in .stat; mirrors.yml is the project-wide value and the
    lint requires the two to agree, so taking the first entry here keeps a local
    ``--publish-registry`` override working without a second source of truth.
    """
    entries = [e for e in (stat.get("npm_publish") or []) if isinstance(e, dict)]
    configured = str(entries[0].get("registry") or "") if entries else ""
    if configured:
        return normalize_registry(configured)
    return normalize_registry(mirror.npm.publish if mirror else "")


def build_variables(
    target: rl.Target,
    stat: dict,
    layers: rl.Layers,
    recipe_dir: str,
    steps_dir: str,
    template_name: str = "action.template.yml",
    mirror: mo.MirrorConfig | None = None,
    variant: str = rl.DEFAULT_VARIANT,
) -> tuple[dict, dict[str, str]]:
    variables: dict = {}
    flatten("", stat, variables)

    # Optional metadata is exposed as empty strings so templates can reference it
    # unconditionally; only genuine typos end up as unresolved placeholders.
    for key in (
        "upstream.repo",
        "upstream.ref",
        "upstream.subdir",
        "source.url",
        "source.sha256",
        "npm.name",
        "npm.version",
        "npm.registry",
        "artifacts.path",
    ):
        variables.setdefault(key, "")

    # Which toolchain the recipe asks for decides where the steps run: a native
    # recipe builds and tests inside the riscv64 container (qemu), a cross recipe
    # builds on the host architecture with a riscv64 cross toolchain and tests in
    # the riscv64 container, so the artifact is still exercised on its own CPU.
    cross = rl.toolchain_kind(stat) == rl.TOOLCHAIN_CROSS
    if cross:
        build_platform = "linux/amd64"
        build_dockerfile = "docker/riscv64-cross.Dockerfile"
    else:
        build_platform = "linux/riscv64"
        build_dockerfile = (
            musl_template_dockerfile()
            if variant == "musl"
            else "docker/riscv64-toolchain.Dockerfile"
        )
    # The image pair is chosen by (toolchain, ABI), not by toolchain alone: a glibc
    # toolchain cannot produce a musl binary, and the musl one is a different image.
    build_image = IMAGES[(rl.toolchain_kind(stat), variant)]
    # The test image is the *runtime* the artifact was built for. Testing a musl
    # binary in a glibc container does not fail loudly - it fails confusingly, or not
    # at all when the loader happens to resolve - so the pair is fixed here and
    # asserted once more on the host (see the template's libc check).
    test_image = IMAGES[("native", variant)]

    # A hardware run verifies as many ABIs as the recipe scopes it to, and the rest is
    # reported as not verified rather than counted as a pass (D43, stage 6).
    declared_variants = rl.variants_of(stat)
    # ABIs the artifact can run on beyond the one this job builds (CX9). One static
    # build covering two libcs is the case: the second ABI gets its own test step,
    # because the main step's image must stay the runtime the artifact was built for.
    covered_variants = rl.covers_of(stat)
    extra_covered = [abi for abi in covered_variants if abi not in declared_variants]
    if len(extra_covered) > 1:
        raise RenderError(
            f"{target.pkg}@{target.ver}: covers adds {extra_covered}; the template has "
            "one coverage test step, so declare at most one ABI beyond variants for now"
        )
    physical_variants = rl.physical_variants_of(stat)
    unverified_variants = [item for item in declared_variants if item not in physical_variants]

    main_name = rl.main_publish_name(stat, target.pkg)
    variables.update(
        {
            "pkg.name": main_name,
            "pkg.dirname": target.pkg.split("/")[-1],
            "pkg.full": target.pkg,
            "pkg.version": target.ver,
            "pkg.ident": target.ident,
            "pkg.slug": target.slug_pkg,
            "pkg.artifact": target.artifact_name,
            "pkg.target": f"{target.pkg}/{target.ver}",
            "recipe.dir": recipe_dir,
            "src.dir": SRC_DIR,
            "steps.dir": steps_dir,
            "has.patches": bool(layers.patches),
            "job.cross": cross,
            "job.toolchain": rl.toolchain_kind(stat),
            "build.platform": build_platform,
            "build.image": build_image,
            "build.dockerfile": build_dockerfile,
            "test.platform": "linux/riscv64",
            "test.image": test_image,
            "riscv.triple": RISCV_TARGET_TRIPLES[variant],
            # Which ABI this job builds. Snippets read the environment variables rather
            # than this placeholder; it is here so the template can name the image, the
            # assertion and the logs after it.
            "target.variant": variant,
            "target.libc": variant,
            # Which ABIs a *hardware* run may verify (D43, stage 6). A recipe that
            # builds two ABIs but scopes verification to one says so here, and the
            # action reports the other as not verified instead of implying a pass.
            "target.physical_variants": " ".join(physical_variants),
            "target.physical_unverified": " ".join(unverified_variants),
            "target.physical_libc": physical_variants[0],
            "has.unverified_variants": bool(unverified_variants),
            # Where the artifact runs, which is what the homepage's arch list reports
            # (Q10) - and the ABI, if any, that needs the coverage test step.
            "target.covers": " ".join(covered_variants),
            "has.extra_covers": bool(extra_covered),
            "extra.abi": extra_covered[0] if extra_covered else declared_variants[0],
            "extra.image": IMAGES[("native", extra_covered[0] if extra_covered else declared_variants[0])],
            # The image *tag* alone: CI resolves images by repository + tag, and the other
            # userspace is the same repository one tag over, so a step can derive it from
            # the image it was already given instead of hardcoding a registry name.
            "extra.image_tag": extra_covered[0]
            if extra_covered and extra_covered[0] == "musl"
            else "riscv64",
            # Repository-relative path to the scripts a step runs on the host; steps run
            # from the workspace root, so this keeps the invocation independent of the
            # working directory a runner happens to use.
            "repo.scripts": "scripts",
        }
    )

    # npm wiring (D43): the addresses come from mirrors.yml, and every container run is
    # handed them, so no snippet has to know where a registry lives. Only addresses are
    # rendered - what the registry *contains* never enters the build key here, though a
    # changed address does, which is what makes a mirror swap rebuild rather than reuse.
    if mirror is not None:
        variables.update(
            {
                "mirror.npm.dependencies": mirror.npm.dependencies,
                "mirror.npm.baseline": mirror.npm.baseline,
                "mirror.npm.publish": mirror.npm.publish,
                "mirror.npm.userconfig": mo.NPMRC_PATH_IN_CONTAINER,
                "mirror.npm.credential": mirror.npm.needs_credential,
                "mirror.npm.token_env": mirror.npm.token_env,
                "mirror.npm.dart": mo.nerf_dart(mirror.npm.dependencies),
                "mirror.npm.auth_field": mirror.npm.auth_field,
                "npm.publish.registry": resolve_publish_registry(stat, mirror),
            }
        )

    artifact_glob = rl.artifact_glob(stat, variant)
    physical_section = stat.get("physical") if isinstance(stat.get("physical"), dict) else {}
    if is_physical_template(template_name):
        # Read registry: consumers point at a group repository, which need not be the
        # one this recipe publishes to (D41). Auth belongs to the read side only, so a
        # recipe that publishes with basic credentials can still read anonymously.
        registry = normalize_registry(
            str(physical_section.get("registry") or "")
        )
        variables.setdefault("physical.registry", registry)
        variables["physical.registry"] = normalize_registry(
            str(variables.get("physical.registry") or registry)
        )
        variables.setdefault(
            "physical.auth", str(physical_section.get("auth") or rl.PHYSICAL_AUTH_NONE)
        )
        variables.setdefault(
            "physical.source",
            str(physical_section.get("source") or rl.DEFAULT_PHYSICAL_SOURCE),
        )
        variables.setdefault("physical.token_env", str(physical_section.get("token_env") or ""))

    scripts: dict[str, str] = {
        name: rl.read_snippet(path) for name, path in layers.commands.items()
    }

    if is_physical_template(template_name):
        # The hardware action renders install + verify only. A recipe may override the
        # install step (commands/install) but does not have to: how a published package
        # is installed is the same everywhere, and one generated copy cannot drift.
        allowed = ("install", "verify")
        scripts = {name: body for name, body in scripts.items() if name in allowed}
        if "install" not in scripts:
            scripts["install"] = generate_install(target, variables)
        scripts["physical"] = generate_physical(target, variables)
        return variables, scripts

    allowed = ("fetch", "patch", "build", "test", "publish")
    scripts = {name: body for name, body in scripts.items() if name in allowed}

    if "fetch" not in scripts:
        scripts["fetch"] = generate_fetch(stat)
    if "patch" not in scripts and layers.patches:
        scripts["patch"] = generate_patch(layers.patches, recipe_dir)
    if "publish" not in scripts:
        scripts["publish"] = generate_publish(
            stat, target, artifact_glob, recipe_dir, variant
        )

    return variables, scripts


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------


def check_rendered(
    target: rl.Target, rendered: str, template_name: str = "action.template.yml"
) -> list[str]:
    """Structural checks on the rendered action.

    The expected step names depend on the template: the build action has the five steps
    of the pipeline, the hardware action has one (it installs and verifies, and nothing
    else - see .dsh/plan.md D41).
    """
    if is_physical_template(template_name):
        expected_steps = ("verify",)
    else:
        expected_steps = ("fetch", "build", "test", "publish")
    problems: list[str] = []
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise RenderError("PyYAML is required to validate the rendered action") from exc

    try:
        data = yaml.safe_load(rendered)
    except yaml.YAMLError as exc:
        return [f"{target.ident}: rendered action is not valid YAML: {exc}"]

    if not isinstance(data, dict):
        return [f"{target.ident}: rendered action is not a mapping"]

    runs = data.get("runs") or {}
    if runs.get("using") != "composite":
        problems.append(f"{target.ident}: runs.using must be 'composite'")
    steps = runs.get("steps") or []
    if not steps:
        problems.append(f"{target.ident}: rendered action has no steps")

    names = [str(step.get("name", "")) for step in steps if isinstance(step, dict)]
    for expected in expected_steps:
        if not any(expected in name for name in names):
            problems.append(f"{target.ident}: missing step for '{expected}'")

    for step in steps:
        if not isinstance(step, dict):
            continue
        if "uses" in step:
            continue
        if not step.get("shell"):
            problems.append(
                f"{target.ident}: step '{step.get('name')}' has no shell (composite actions require it)"
            )
        body = str(step.get("run", ""))
        if not body.strip():
            problems.append(f"{target.ident}: step '{step.get('name')}' has an empty run")
    return problems


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------


def render_target(
    root: Path,
    pkg: str,
    ver: str,
    template: Path,
    overrides: dict[str, str] | None = None,
    *,
    steps_dir: str | None = None,
    allow_unresolved: bool = False,
    publish_scope: str | None = None,
    publish_registry: str | None = None,
    physical_registry: str | None = None,
    variant: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Render one recipe.

    Returns ``(action_yaml, scripts)`` where ``scripts`` maps snippet names to
    the shell content that belongs in ``<out-dir>/steps/<name>.sh``.
    """
    template_name = template.name
    target = rl.find_target(root, pkg, ver)
    stat = rl.load_stat(target)
    declared = rl.variants_of(stat)
    if variant is None:
        variant = declared[0]
    elif variant not in declared:
        raise RenderError(
            f"{target.ident} declares variants {declared}; cannot render for '{variant}' "
            "(the matrix only runs declared ABIs)"
        )
    target = rl.Target(
        pkg=target.pkg, ver=target.ver, path=target.path, variant=variant
    )
    for dotted, value in (overrides or {}).items():
        apply_override(stat, dotted, value)
    if publish_scope:
        apply_publish_scope(stat, publish_scope)
    if publish_registry:
        apply_publish_registry(stat, publish_registry)
    if physical_registry:
        apply_physical_registry(stat, physical_registry)

    problems = rl.validate_stat(target, stat)
    layers = rl.resolve_layers(root, target)
    problems.extend(f"{target.ident}: {p}" for p in layers.problems)

    required = rl.required_snippets_for(template_name)
    for name in required:
        if name not in layers.commands:
            problems.append(
                f"{target.ident}: required command snippet '{name}' is missing "
                f"(looked in commands/ of the version and of common/); "
                f"the {template_name} template needs {', '.join(required)}"
            )

    # Declaring hardware verification without saying what proves the artifact runs
    # would render an action that installs and checks nothing.
    if is_physical_template(template_name):
        if not stat.get("physical"):
            problems.append(
                f"{target.ident}: the physical template needs a physical: section in "
                ".stat (registry, auth, source) - see docs/recipe-spec.md"
            )
    elif "verify" in layers.commands and not stat.get("physical"):
        problems.append(
            f"{target.ident}: commands/verify exists but .stat has no physical: "
            "section, so nothing ever runs it"
        )
    if problems:
        raise RenderError("\n".join(problems))

    try:
        mirror = mo.load(root)
    except mo.MirrorsError as exc:
        problems.append(f"{target.ident}: {exc}")
        raise RenderError("\n".join(problems)) from exc

    recipe_dir = rl.relative_recipe_dir(root, target)
    if steps_dir is None:
        steps_dir = f".rendered/{target.slug_pkg}/{target.slug_ver}"
    variables, scripts = build_variables(
        target, stat, layers, recipe_dir, steps_dir, template_name, mirror, target.variant
    )
    text = template.read_text(encoding="utf-8")
    rendered = render_template(text, variables, allow_unresolved=allow_unresolved)

    problems.extend(check_rendered(target, rendered, template_name))
    if problems:
        raise RenderError("\n".join(problems))
    return rendered, scripts


def apply_override(stat: dict, dotted: str, value: str) -> None:
    """Set ``stat`` field addressed by a dotted path (``npm_publish.0.registry``)."""
    parts = dotted.split(".")
    node = stat
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if isinstance(node, list):
            try:
                position = int(part)
            except ValueError as exc:
                raise RenderError(f"override '{dotted}': list index expected, got '{part}'") from exc
            if position >= len(node):
                raise RenderError(f"override '{dotted}': index {position} out of range")
            if last:
                node[position] = value
            else:
                node = node[position]
        elif isinstance(node, dict):
            if last:
                node[part] = value
            else:
                if part not in node or not isinstance(node[part], (dict, list)):
                    node[part] = {}
                node = node[part]
        else:
            raise RenderError(f"override '{dotted}': cannot descend into '{part}'")


def apply_publish_scope(stat: dict, scope: str) -> None:
    """Rewrite the npm scope of every publish target, references included.

    GitHub Packages only accepts packages whose scope equals the repository owner,
    so a fork cannot publish a package under the upstream scope. Rewriting here
    keeps the recipe
    untouched and makes the rename explicit at render time.
    """
    clean = scope.strip().lstrip("@").strip("/")
    if not clean:
        raise RenderError("--publish-scope needs a non-empty scope name")

    entries = [e for e in (stat.get("npm_publish") or []) if isinstance(e, dict)]
    renamed: dict[str, str] = {}
    for entry in entries:
        name = str(entry.get("name") or "")
        if not name:
            continue
        local = name.split("/", 1)[1] if name.startswith("@") and "/" in name else name
        renamed[name] = f"@{clean}/{local}"

    for entry in entries:
        name = str(entry.get("name") or "")
        if name in renamed:
            entry["name"] = renamed[name]
        requires = entry.get("requires")
        if isinstance(requires, list):
            entry["requires"] = [renamed.get(str(dep), str(dep)) for dep in requires]


def apply_publish_registry(stat: dict, registry: str) -> None:
    """Point every publish target at one registry (local, fork, or mirror)."""
    url = registry.strip().rstrip("/")
    if not url:
        raise RenderError("--publish-registry needs a registry URL")
    for entry in stat.get("npm_publish") or []:
        if isinstance(entry, dict):
            entry["registry"] = url


def apply_physical_registry(stat: dict, registry: str) -> None:
    """Point the hardware run's read registry at another URL (fork, mirror, rehearsal)."""
    url = registry.strip()
    if not url:
        raise RenderError("--physical-registry needs a registry URL")
    if not isinstance(stat.get("physical"), dict):
        stat["physical"] = {}
    stat["physical"]["registry"] = url


def cmd_check_all(args: argparse.Namespace) -> int:
    root = Path(args.root)
    targets = rl.enumerate_targets(root)
    if not targets:
        print(f"no recipes found under {root}")
        return 0

    # Both templates are checked by default: a recipe is only as useful as the two
    # actions rendered from it, and a hardware template that fails to render for a
    # recipe is a hole nobody notices until a publish happens.
    templates: list[Path] = [Path(DEFAULT_TEMPLATE)]
    if args.template != DEFAULT_TEMPLATE:
        templates = [Path(args.template)]
    elif Path(DEFAULT_PHYSICAL_TEMPLATE).is_file():
        templates.append(Path(DEFAULT_PHYSICAL_TEMPLATE))

    failures = 0
    for problem in rl.repository_problems(root):
        failures += 1
        print(f"[FAIL] repository: {problem}")

    for template in templates:
        if not template.is_file():
            failures += 1
            print(f"[FAIL] template missing: {template} (rendered actions cannot be checked)")
            continue
        physical = is_physical_template(template.name)
        for target in targets:
            if physical:
                stat = rl.load_stat(target)
                # Two different situations, and conflating them was a hole: a recipe
                # without a `physical:` section simply is not hardware-verified, while a
                # recipe that declares `physical:` has promised a hardware check - if it
                # then has no snippet to run, the promise is broken and the hardware run
                # would verify nothing. Skipping the second one silently shipped that.
                if not stat.get("physical"):
                    print(
                        f"[SKIP] {target.ident}  (physical: no physical: section, so this "
                        "recipe does not claim hardware verification)"
                    )
                    continue
                layers = rl.resolve_layers(root, target)
                missing = [
                    name
                    for name in rl.required_snippets_for(template.name)
                    if name not in layers.commands
                ]
                if missing:
                    failures += 1
                    print(f"[FAIL] {target.ident} ({template.name})")
                    print(
                        f"       the recipe declares physical: but commands/"
                        f"{', commands/'.join(missing)} is missing - the hardware run "
                        "would have nothing to verify"
                    )
                    continue
            try:
                rendered, scripts = render_target(
                    root,
                    target.pkg,
                    target.ver,
                    template,
                    {},
                    allow_unresolved=args.allow_unresolved,
                    physical_registry=args.physical_registry,
                )
            except RenderError as exc:
                failures += 1
                print(f"[FAIL] {target.ident} ({template.name})")
                for line in str(exc).splitlines():
                    print(f"       {line}")
                continue
            if not physical:
                problems = check_patches.check_target(
                    target, rl.load_stat(target), network=args.check_patches_network
                )
                for problem in problems:
                    failures += 1
                    print(f"[FAIL] {problem}")
            steps = rendered.count("\n    - name:")
            rendered_bytes = sum(len(body) for body in scripts.values())
            print(
                f"[ OK ] {target.ident} ({template.name})  "
                f"(steps≈{steps}, scripts={','.join(sorted(scripts))}, "
                f"{len(rendered)} bytes {rendered_bytes})"
            )

    # Upstream increments are documentation-grade, but a patch that cannot be
    # submitted is worse than no patch: check them together with the recipes.
    checked, increment_problems = check_patches.check_all(
        root, network=args.check_patches_network
    )
    for problem in increment_problems:
        failures += 1
        print(f"[FAIL] {problem}")
    if checked:
        print(f"       ({checked} recipe(s) carry upstream increments)")

    print(
        f"\nchecked {len(targets)} recipe(s) against {len(templates)} template(s), "
        f"{failures} failure(s)"
    )
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a recipe into a composite action")
    parser.add_argument("--pkg", help="package name, e.g. @scope/name")
    parser.add_argument("--ver", help="version directory, e.g. 1.2.3")
    parser.add_argument("--root", default=DEFAULT_ROOT, help="recipes root (default: packages)")
    parser.add_argument(
        "--template", default=DEFAULT_TEMPLATE, help=f"action template (default: {DEFAULT_TEMPLATE})"
    )
    parser.add_argument(
        "--check-patches-network",
        action="store_true",
        help="also clone the pinned upstream ref and run git apply --check on increments",
    )
    parser.add_argument("--out", help="output file for the rendered action")
    parser.add_argument(
        "--out-dir",
        help="output directory: writes action.yml and steps/*.sh (preferred over --out)",
    )
    parser.add_argument(
        "--steps-dir",
        help="workspace-relative directory the action refers to (default: --out-dir); "
        "used by the golden test so the rendered paths do not depend on where it is written",
    )
    parser.add_argument(
        "--override",
        action="append",
        default=[],
        metavar="PATH=VALUE",
        help="override a .stat field, e.g. npm_publish.0.registry=http://127.0.0.1:4873",
    )
    parser.add_argument(
        "--publish-scope",
        help="rewrite the npm scope of every publish target (forks publishing to "
        "GitHub Packages need scope == repository owner)",
    )
    parser.add_argument(
        "--publish-registry",
        help="point every publish target at this registry URL",
    )
    parser.add_argument(
        "--physical-registry",
        help="point the hardware run's read registry at this URL "
        "(default: physical.registry from .stat)",
    )
    parser.add_argument(
        "--variant",
        default=None,
        choices=list(rl.VARIANTS),
        help="which ABI this action is rendered for (default: the recipe's first "
        "declared variant, usually glibc); it picks the images and hands the ABI to "
        "every container run",
    )
    parser.add_argument(
        "--allow-unresolved",
        action="store_true",
        help="keep unresolved placeholders instead of failing (debugging only)",
    )
    parser.add_argument(
        "--check-all",
        action="store_true",
        help="render every recipe, validate it and report (no files written)",
    )
    args = parser.parse_args(argv)

    overrides: dict[str, str] = {}
    for item in args.override:
        if "=" not in item:
            parser.error(f"--override expects PATH=VALUE, got '{item}'")
        key, value = item.split("=", 1)
        overrides[key.strip()] = value

    if args.check_all:
        return cmd_check_all(args)

    if not args.pkg or not args.ver:
        parser.error("--pkg and --ver are required (or use --check-all)")
    if not args.out and not args.out_dir:
        parser.error("either --out-dir (preferred) or --out is required")

    out_dir = Path(args.out_dir) if args.out_dir else None
    steps_dir = args.steps_dir or (out_dir.as_posix() if out_dir else None)

    try:
        rendered, scripts = render_target(
            Path(args.root),
            args.pkg,
            args.ver,
            Path(args.template),
            overrides,
            steps_dir=steps_dir,
            allow_unresolved=args.allow_unresolved,
            publish_scope=args.publish_scope,
            publish_registry=args.publish_registry,
            physical_registry=args.physical_registry,
            variant=args.variant,
        )
    except rl.RecipeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except RenderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        target_path = out_dir / "action.yml"
        target_path.write_text(rendered, encoding="utf-8")
        steps_path = out_dir / "steps"
        steps_path.mkdir(exist_ok=True)
        for name, content in sorted(scripts.items()):
            script_path = steps_path / f"{name}.sh"
            script_path.write_text(content.rstrip("\n") + "\n", encoding="utf-8")
            script_path.chmod(0o755)
        if "publish" in scripts:
            # The publish step delegates manifest work to this helper; it travels with
            # the steps so the workflow never has to pass a path in.
            helper_path = steps_path / MANIFEST_HELPER
            helper_path.write_text(manifest_helper_source(), encoding="utf-8")
            helper_path.chmod(0o755)
        print(
            f"rendered {args.pkg}@{args.ver} -> {out_dir}"
            f" (action.yml + {len(scripts)} script(s))"
        )
    else:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
        print(f"rendered {args.pkg}@{args.ver} -> {out} ({len(rendered)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
