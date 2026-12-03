set -euo pipefail

# The registry this build installs from serves an incomplete copy of yargs 17.7.3, the
# CLI dependency of mocha (upstream's test runner): its build/index.cjs is missing, so
# `npm test` dies with MODULE_NOT_FOUND before a single upstream test runs. 17.7.2 is the
# same release line with that file present, so the pin below is what makes the suite
# runnable at all. It is a pin on a *dependency*, not on what this recipe publishes, and
# it goes away with the registry entry that caused it -
# .dsh/change-logs/组仓库依赖与多C库-2026-12-02.md §14.
npm pkg set "overrides.yargs=17.7.2"

# Install the JS side without running upstream lifecycle scripts: node-gyp-build
# would only look for a prebuilt binary, and we want a from-source build.
npm install --ignore-scripts --no-audit --no-fund

# node-gyp is provided by the toolchain image; fall back to npm for images that
# only ship the bundled npm copy.
if ! command -v node-gyp >/dev/null 2>&1; then
  npm install -g node-gyp --no-audit --no-fund
fi

node-gyp rebuild

# Which C library this job builds for. The prebuild's *file name* carries it
# (bufferutil.glibc.node / bufferutil.musl.node): node-gyp-build resolves the libc from
# the name tags, and an untagged file would match both libcs - a musl consumer would
# load a glibc binary and fail at load time (D43/V4).
libc="${RISCV_LIBC:-glibc}"
case "$libc" in
  # The markers are prefixes of nothing they could also match: glibc's loader path
  # contains "libc.so.6", musl's "libc.musl". A looser marker would accept both and
  # defeat the check (that is how a glibc binary ends up under a musl name).
  glibc) loader_marker="libc.so.6" ;;
  musl) loader_marker="libc.musl" ;;
  *) echo "ERROR: RISCV_LIBC=$libc is not a known ABI" >&2; exit 1 ;;
esac

mkdir -p prebuilds/linux-riscv64
artifact="prebuilds/linux-riscv64/bufferutil.$libc.node"
cp build/Release/bufferutil.node "$artifact"

# The build image and the ABI have to agree, and this is the cheapest place to notice
# that they do not: a glibc toolchain asked to build for musl would otherwise ship the
# glibc binary under a musl name, which fails only on a consumer's machine.
links="$(ldd "$artifact" 2>/dev/null || true)"
case "$links" in
  *"statically linked"*|*"Not a dynamic executable"*)
    echo "[build] $artifact is statically linked (no C library dependency)" ;;
  *)
    printf '%s' "$links" | grep -q "$loader_marker" \
      || { echo "ERROR: $artifact does not link against $loader_marker" >&2
           printf '%s\n' "$links" >&2
           echo "  the build image is not a $libc image (RISCV_LIBC=$libc)" >&2
           exit 1; } ;;
esac

ls -l prebuilds/linux-riscv64/
file "$artifact"
