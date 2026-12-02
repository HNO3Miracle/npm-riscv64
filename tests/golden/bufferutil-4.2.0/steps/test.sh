#!/usr/bin/env bash
# Tests the prebuild the way a consumer on this platform uses it: upstream's own
# suite, plus the riscv64 cases upstream has no way to run.
#
# This step only ever runs on riscv64 (.dsh/plan.md N1), so nothing here may assume
# another architecture. A case that would need one belongs in
# tests/riscv64-skip.txt with its reason, never in an edited upstream test file.
set -euo pipefail

pkg=bufferutil
# This job built one ABI; the artifact it staged is named after it, and the assertions
# below are about that one file. The published package carries one such file per ABI.
libc="${RISCV_LIBC:-glibc}"
artifact="prebuilds/linux-riscv64/$pkg.$libc.node"
case "$libc" in
  glibc) loader_marker="libc.so.6" ;;
  musl) loader_marker="libc.musl" ;;
  *) echo "ERROR: RISCV_LIBC=$libc is not a known ABI" >&2; exit 1 ;;
esac

fail() { echo "ERROR: $*" >&2; exit 1; }

# Upstream cases to skip, read from the recipe: one case per line, "#" starts the
# reason. The list is data for this step, not part of the build.
skips=()
recipe_dir="${RECIPE_DIR:-}"
if [ -n "$recipe_dir" ] && [ -f "$recipe_dir/tests/riscv64-skip.txt" ]; then
  while IFS= read -r line; do
    line="${line%%#*}"
    line="$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    if [ -n "$line" ]; then
      skips+=("$line")
    fi
  done < "$recipe_dir/tests/riscv64-skip.txt"
fi

echo "== upstream suite (npm test runs mocha)"
if [ "${#skips[@]}" -gt 0 ]; then
  pattern="$(printf '%s\n' "${skips[@]}" | paste -sd'|' -)"
  echo "skipped on riscv64: $pattern"
  npm test -- --grep "^($pattern)$" --invert
else
  npm test
fi

echo "== riscv64 prebuild: $artifact"
[ -f "$artifact" ] || fail "missing artifact $artifact"
file "$artifact"
file "$artifact" | grep -Eqi 'risc-?v' || fail "artifact is not a RISC-V object"

# The file this ABI ships has to be the C library it was named for. The host asserted
# that the test image is a $libc runtime before the build started; this asserts that the
# *artifact* is, which is the half a wrong build image would fake.
links="$(ldd "$artifact" 2>/dev/null || true)"
case "$links" in
  *"statically linked"*|*"Not a dynamic executable"*)
    echo "[test] statically linked: no C library dependency to check" ;;
  *)
    printf '%s' "$links" | grep -q "$loader_marker" \
      || { printf '%s\n' "$links" >&2
           fail "$artifact does not link against $loader_marker (it is not a $libc binary)" ; } ;;
esac

# The overlay copies the whole prebuilds/linux-riscv64 directory into the upstream
# package, so anything else that lands here is published too: exactly one file,
# named the way node-gyp-build expects it.
shipped=("prebuilds/linux-riscv64"/*)
[ "${#shipped[@]}" -eq 1 ] || fail "prebuilds/linux-riscv64 holds ${#shipped[@]} entries, the overlay must add exactly one file"
[ -f "${shipped[0]}" ] || fail "the overlay must hold a file, got ${shipped[0]}"
[ "$(basename "${shipped[0]}")" = "$pkg.$libc.node" ] || fail "expected $pkg.$libc.node, got $(basename "${shipped[0]}")"

# A consumer installs from a registry, where build/ does not exist: node-gyp-build
# must then resolve the prebuild this recipe publishes instead of compiling.
if [ -d build ]; then
  mv build build.hidden
  trap 'mv build.hidden build' EXIT
fi

node - "$libc" <<'EOF'
const assert = require('node:assert');
const [, , libc] = process.argv;
const resolved = require('node-gyp-build').path(__dirname);
assert.ok(
  resolved.includes('prebuilds/linux-riscv64'),
  `expected the riscv64 prebuild, got: ${resolved}`
);
// The tag is what a consumer's loader selects on, so it has to be this ABI's own file:
// a shared or wrongly tagged name would hand the glibc binary to a musl install.
assert.ok(
  resolved.endsWith(`bufferutil.${libc}.node`),
  `expected bufferutil.${libc}.node, got: ${resolved}`
);

const { mask, unmask } = require(resolved);
const payload = Buffer.from('ruyi-riscv64-bufferutil');
const key = Buffer.from('0123456789abcdef');
const masked = Buffer.alloc(payload.length);

mask(payload, key, masked, 0, payload.length);
assert.notDeepStrictEqual(masked, payload, 'mask must change the payload');
unmask(masked, key);
assert.deepStrictEqual(masked, payload, 'unmask must restore the payload');

console.log(`bufferutil ok: ${resolved} round-tripped ${payload.length} bytes`);
EOF
