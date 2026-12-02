#!/bin/bash
# Builds the native binding for riscv64 and stages it as its own package. Runs in
# the cross image (amd64 + riscv64 cross toolchain): the workspace is large, and
# qemu turns a three minute build into hours.
#
# The binding goes into out/binding/, not into the wrapper: upstream ships the binary
# as @rolldown/binding-<arch>-<abi>, and the wrapper's loader finds it there by
# package name. Staging it inside the wrapper instead would put a riscv64 binary in
# a package that every architecture installs.
set -euo pipefail

# Which C library this job builds for. napi-rs spells it "gnu" (glibc) or "musl" in both
# the package name and the binary name, and upstream's loader looks the package up by
# that spelling - it is not ours to choose (D43/V6).
libc="${RISCV_LIBC:-glibc}"
case "$libc" in
  glibc) abi="gnu" ;;
  musl) abi="musl" ;;
  *) echo "ERROR: RISCV_LIBC=$libc is not a known ABI" >&2; exit 1 ;;
esac

TARGET="${RISCV_TARGET:-riscv64gc-unknown-linux-$abi}"
# napi-rs names the binary after the crate and the platform package after the target.
BINDING_NAME="rolldown-binding.linux-riscv64-$abi.node"
# One directory per ABI: the publish job merges every variant's tree into one workspace,
# and a publish packs its directory wholesale, so a shared directory would ship both
# binaries inside both platform packages.
BINDING_DIR="out/binding-$libc"
WRAPPER="out/rolldown"

test -d "$WRAPPER/dist" || {
  echo "ERROR: the wrapper is missing ($WRAPPER/dist); the fetch step places it there" >&2
  exit 1
}

echo "[build] cargo build --release -p rolldown_binding --target $TARGET"
# Only the binding crate is built. The workspace's own JS tooling (@oxc-node/core,
# rolldown's bundler) is not needed and could not run here anyway.
cargo build --release -p rolldown_binding --target "$TARGET"

# napi-rs names the cdylib after the crate; the platform package wants the platform name.
mkdir -p "$BINDING_DIR"
install -m 0644 "target/$TARGET/release/librolldown_binding.so" "$BINDING_DIR/$BINDING_NAME"

if ! file -b "$BINDING_DIR/$BINDING_NAME" | grep -q "RISC-V"; then
  echo "ERROR: $BINDING_DIR/$BINDING_NAME is not a RISC-V object:" >&2
  file "$BINDING_DIR/$BINDING_NAME" >&2
  exit 1
fi

# The C library the cross toolchain actually linked matters more here than anywhere
# else: a glibc-linked rolldown binding named "-musl" would load on a musl consumer
# only by accident, or not at all.
links="$(riscv64-linux-"$abi"-objdump -p "$BINDING_DIR/$BINDING_NAME" 2>/dev/null \
  | sed -n 's/^ *NEEDED *//p' | head -5 || true)"
if [ -z "$links" ]; then
  echo "ERROR: cannot read the dynamic section of $BINDING_DIR/$BINDING_NAME" >&2
  exit 1
fi
printf '%s\n' "$links"
# The spellings differ, and a prefix match would not: glibc's C library is "libc.so.6"
# and musl's is "libc.so", so `grep libc.so` accepts both - which is exactly how a
# glibc binary gets published under a musl name (the stage-5 pilot did it).
if printf '%s\n' "$links" | grep -qx "libc.so.6"; then
  actual="glibc"
elif printf '%s\n' "$links" | grep -qx "libc.so"; then
  actual="musl"
else
  echo "ERROR: $BINDING_NAME links against no C library we recognise (${abi} expected):" >&2
  printf '%s\n' "$links" >&2
  exit 1
fi
if [ "$actual" != "$libc" ]; then
  echo "ERROR: $BINDING_NAME is linked against $actual, but this job builds $libc" >&2
  printf '%s\n' "$links" >&2
  echo "  the toolchain and the target have to agree: RISCV_TARGET is" >&2
  echo "  $TARGET, and the cross linker for that target has to be the $libc one" >&2
  exit 1
fi

# The directory becomes a package with exactly one binary in it; a stray file there
# would be published alongside it.
count=$(find "$BINDING_DIR" -mindepth 1 -maxdepth 1 | wc -l)
if [ "$count" -ne 1 ]; then
  echo "ERROR: $BINDING_DIR holds $count entries; only the binding belongs there" >&2
  find "$BINDING_DIR" -mindepth 1 -maxdepth 1 >&2
  exit 1
fi

echo "[build] binding: $BINDING_DIR/$BINDING_NAME ($(du -h "$BINDING_DIR/$BINDING_NAME" | cut -f1))"
