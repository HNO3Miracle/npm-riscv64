# syntax=docker/dockerfile:1
#
# riscv64 **musl** build and test environment for npm native addons.
#
# Every other image here is glibc-based; this one exists because a musl artifact cannot
# be built - or, more importantly, tested - in a glibc environment (D43/V4). A binary
# linked against musl's loader either does not start or starts through a loader that
# happens to be present, and a "test" that runs it in the wrong rootfs reports whatever
# it feels like. So the musl variant gets the runtime it targets.
#
# Alpine is the musl riscv64 distribution that actually exists; the alternative would be
# a musl toolchain bolted onto a glibc rootfs and a test step in a rootfs whose loader is
# not the one the artifact links against, which is the confusion this image removes.
#
# Used for:
#   * `toolchain: native` + `variants: [musl]` - build and test here (both run under
#     qemu when the host is not riscv64, which for a small C addon is fine);
#   * the *test* step of a musl recipe built through the cross image (the fast path for
#     something as heavy as rolldown: build on amd64, test on the target ABI's runtime).
#
# The platform is spelled out for the same reason as the glibc image: a mis-typed build
# must fail loudly instead of producing an amd64 image under a musl riscv64 name.
FROM --platform=linux/riscv64 alpine:3.21

# build-base is gcc/g++/make/musl-dev - node-gyp compiles C and C++ through it, and it
# links against musl because this is Alpine. nodejs-dev carries /usr/include/node, the
# headers node-gyp compiles against (upstream npm's bundled node-gyp is used as-is;
# Alpine does not split it out the way Debian does). bash is required because the action
# runs its steps with `bash`, and the image default is busybox sh.
RUN apk add --no-cache \
        bash \
        build-base \
        ca-certificates \
        curl \
        file \
        git \
        jq \
        nodejs \
        nodejs-dev \
        npm \
        python3

# Prove the loader at build time: this is the file the action's host-side ABI assertion
# looks for, and an image that lacks it would be used for musl tests and pass the wrong
# thing. Failing here is much cheaper than failing in a recipe.
RUN set -eux; \
    test -e /lib/ld-musl-riscv64.so.1 || { \
      echo "ERROR: image has no musl riscv64 loader"; exit 1; \
    }; \
    node -v; npm -v; gcc --version | head -1; \
    # A trivial program, linked the way node-gyp links a prebuild: if this is not a
    # RISC-V musl binary, the image is not what its name promises.
    printf 'int main(void){return 0;}\n' > /tmp/probe.c; \
    gcc -o /tmp/probe /tmp/probe.c; \
    file /tmp/probe; \
    if file /tmp/probe | grep -qi "statically linked"; then :; else \
      ldd /tmp/probe | grep -q "libc.musl-riscv64" \
        || { echo "ERROR: probe is not linked against musl"; exit 1; }; \
    fi; \
    rm -f /tmp/probe /tmp/probe.c

WORKDIR /w
