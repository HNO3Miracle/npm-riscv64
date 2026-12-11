# syntax=docker/dockerfile:1
#
# amd64 build environment that cross-compiles Rust code for riscv64.
#
# Used by recipes that declare `toolchain: cross` in their .stat. The build steps
# run in this image (fast, native compiler speed) and the test step runs in the
# riscv64 image, so the produced artifact is still executed on the target CPU.
#
# Only the *build* moves off the target: nothing here is a riscv64 binary, the
# image just carries the compiler and the cross linker.
#
# The base image is the same Debian release as the riscv64 image, so glibc and
# the C library ABI line up with the runtime the test step uses.
#
# One Dockerfile, two images: `MUSL_CROSS=1` adds the riscv64 musl cross toolchain
# (tag `:cross-musl`). A musl recipe still tests in a musl runtime (`riscv64-musl`),
# but it builds here - compiling rolldown natively under qemu costs an hour, and the
# cross compiler produces the same bytes on an amd64 runner in minutes (D43/V5).
# The glibc image stays free of the musl download so a musl.cc outage cannot break the
# toolchain every other recipe uses.
# amd64 is also the default platform, but it is written out for the same reason as
# the riscv64 image: a mis-typed build should fail loudly instead of producing an
# image for the wrong architecture under a name that promises otherwise. buildx lints
# this ("FROM --platform flag should not use a constant value"); that warning is the
# point of the line - an amd64 cross compiler image built on any host must stay
# amd64, so the value cannot be inherited from the build platform.
FROM --platform=linux/amd64 debian:trixie-slim

# 0 (default) = glibc only; 1 = also carry the riscv64 musl cross toolchain.
ARG MUSL_CROSS=0
# Where that toolchain comes from, and what it must hash to. musl.cc is a small host and
# the download is the one step of this image that reaches outside Debian and Rust; both
# values are overridable so a runner that cannot reach musl.cc needs a build arg, not an
# edit (see .dsh/change-logs/组仓库依赖与多C库-2026-12-02.md §12).
ARG MUSL_CROSS_URL=https://musl.cc/riscv64-linux-musl-cross.tgz
ARG MUSL_CROSS_SHA256=db0bc413bd4a93f2012cc74b9ba0c4af29d8bc18b88e9c61998738ccb918604b

ENV DEBIAN_FRONTEND=noninteractive

# lld is here for one specific failure: the GNU linker that ships with the musl cross
# toolchain (binutils 2.37) cannot link a very large Rust binary - 3048 objects make it
# fail with "bfd_new_link_order failed", measured while building codex. The musl linker
# env var below stays musl-gcc so an existing recipe's link line does not change; a
# recipe that needs lld passes -fuse-ld=lld from its own build snippet, which is why the
# binary only has to exist in the image.
#
# build-essential is the *host* compiler: proc-macro crates and build scripts are
# compiled for the build machine, and cargo needs a native linker for them. cmake
# is needed by crates that build C sources through it - mimalloc (rolldown's
# allocator) requires it, and the failure is a bare "is `cmake` not installed?".
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        cmake \
        curl \
        file \
        git \
        g++-riscv64-linux-gnu \
        gcc-riscv64-linux-gnu \
        jq \
        lld \
        nodejs \
        npm \
        pkg-config \
        python3 \
 && rm -rf /var/lib/apt/lists/*

ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH

# The default toolchain is pinned to what the first Rust recipe needs; a source
# tree that ships its own rust-toolchain.toml overrides it, and rustup then
# installs that version on first use. Both HOME directories are made writable for
# any uid because containers run as the calling user (see the action template),
# and rustup has to be able to install a toolchain into them at run time.
RUN set -eux; \
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --profile minimal --no-modify-path --default-toolchain 1.100.0; \
    rustup target add riscv64gc-unknown-linux-gnu; \
    chmod -R a+rwX "$RUSTUP_HOME" "$CARGO_HOME"; \
    rustc -V; cargo -V; rustup target list --installed

# The musl cross toolchain, on request. musl.cc publishes a self-contained toolchain
# (compiler, binutils, musl headers and sysroot); a distro package would be
# glibc-hosted and link against the glibc sysroot, which is the one thing a musl build
# must not do. The Rust musl target is installed alongside it, and rustup's default
# toolchain for the gnu target stays untouched.
#
# The download is retried and resumable: a runner that cannot connect is a different
# problem from one that downloads slowly, and neither should cost a rebuild of the
# half-hour of apt and rustup above. It is also checksum-verified, so a truncated or
# substituted file fails here rather than as a linker error inside a recipe build.
RUN set -eux; \
    if [ "$MUSL_CROSS" = "1" ]; then \
      for attempt in 1 2 3; do \
        if curl --proto '=https' --tlsv1.2 -fL --retry 5 --retry-all-errors \
             --retry-delay 5 --connect-timeout 20 --max-time 900 -C - \
             "$MUSL_CROSS_URL" -o /tmp/musl-cross.tgz; then \
          break; \
        fi; \
        echo "musl cross toolchain: download attempt $attempt failed" >&2; \
        if [ "$attempt" = 3 ]; then \
          echo "ERROR: cannot download $MUSL_CROSS_URL" >&2; \
          echo "  This is the one step of this image that leaves Debian and Rust. Check that" >&2; \
          echo "  the runner can reach that host (curl's exit 28 means it could not connect," >&2; \
          echo "  not that the file is missing), then retry; or build with" >&2; \
          echo "  --build-arg MUSL_CROSS_URL=<mirror of the same tarball> / " >&2; \
          echo "  --build-arg MUSL_CROSS_SHA256=<its hash>." >&2; \
          exit 1; \
        fi; \
        sleep 10; \
      done; \
      if [ -n "$MUSL_CROSS_SHA256" ]; then \
        # A mismatch is either a corrupted transfer or a tarball musl.cc regenerated; \
        # the fix is the same either way - check the host and update MUSL_CROSS_SHA256. \
        echo "$MUSL_CROSS_SHA256  /tmp/musl-cross.tgz" | sha256sum -c - || { \
          echo "ERROR: $MUSL_CROSS_URL does not hash to MUSL_CROSS_SHA256" >&2; \
          echo "  sha256 of what arrived:" >&2; \
          sha256sum /tmp/musl-cross.tgz >&2; \
          exit 1; \
        }; \
      else \
        echo "musl cross toolchain: no MUSL_CROSS_SHA256 given, skipping the integrity check"; \
      fi; \
      tar -xzf /tmp/musl-cross.tgz -C /opt; \
      rm -f /tmp/musl-cross.tgz; \
      rustup target add riscv64gc-unknown-linux-musl; \
      /opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc --version | head -1; \
      printf 'int main(void){return 0;}\n' > /tmp/probe.c; \
      /opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc -o /tmp/probe /tmp/probe.c; \
      file /tmp/probe; \
      # The toolchain downloaded is the one that was asked for: a glibc toolchain under \
      # this name would build every musl recipe "successfully" and produce glibc binaries. \
      # The interpreter is a program header, not a .dynamic entry, so it is read with -l. \
      if ! /opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-readelf -l /tmp/probe \
           | grep -q "/lib/ld-musl-riscv64.so.1"; then \
        echo "ERROR: the probe this toolchain built is not musl-linked:" >&2; \
        /opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-readelf -l /tmp/probe | head -20 >&2; \
        exit 1; \
      fi; \
      rm -f /tmp/probe /tmp/probe.c; \
      # -fuse-ld=lld needs a linker *named* ld.lld where collect2 looks for it, and \
      # collect2 looks inside the toolchain's own prefix, not at $PATH: with apt lld \
      # installed and /usr/bin/ld.lld in PATH, musl-gcc still fails with \
      # "collect2: fatal error: cannot find 'ld'". These two names are what make it work. \
      for d in /opt/riscv64-linux-musl-cross/bin /opt/riscv64-linux-musl-cross/riscv64-linux-musl/bin; do \
        ln -sf /usr/bin/ld.lld "$d/ld.lld"; \
        ln -sf /usr/bin/ld.lld "$d/riscv64-linux-musl-ld.lld"; \
      done; \
      /opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc --version >/dev/null \
        && echo "musl cross toolchain: lld reachable as ld.lld"; \
    else \
      echo "musl cross toolchain not requested (MUSL_CROSS=$MUSL_CROSS)"; \
    fi

# Linker and target compiler, spelled the way cargo expects them. Keeping these
# in the image means a recipe build snippet does not have to restate the cross
# wiring; it only has to pass --target.
#
# The musl entries point into the toolchain installed above; they are inert in the
# glibc-only image, where that target is not even installed, so a build for it fails
# instead of silently linking against glibc.
ENV CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_GNU_LINKER=riscv64-linux-gnu-gcc \
    CC_riscv64gc_unknown_linux_gnu=riscv64-linux-gnu-gcc \
    CXX_riscv64gc_unknown_linux_gnu=riscv64-linux-gnu-g++ \
    AR_riscv64gc_unknown_linux_gnu=riscv64-linux-gnu-ar \
    CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_MUSL_LINKER=/opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc \
    CC_riscv64gc_unknown_linux_musl=/opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc \
    CXX_riscv64gc_unknown_linux_musl=/opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-g++ \
    AR_riscv64gc_unknown_linux_musl=/opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-ar \
    PATH=/opt/riscv64-linux-musl-cross/bin:/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Cargo caches live in the workspace HOME the action creates, so they survive from
# one step to the next and never land in the image layer.
ENV CARGO_HOME=/w/.container-home/cargo

WORKDIR /w
