"use strict";
// Moves the riscv64 binary out of @oven/bun-linux-riscv64 into this package, as
// upstream's install.js does for the other platforms.
const fs = require("fs");
const path = require("path");
const { spawnSync } = require("child_process");

const module_ = "@oven/bun-linux-riscv64";
let exe;
try {
  exe = require.resolve(path.join(module_, "bin", "bun"));
} catch (cause) {
  console.error("Failed to find package \"" + module_ + "\". Was it installed with --no-optional?");
  process.exit(1);
}
const run = spawnSync(exe, ["--version"], { encoding: "utf-8" });
if (run.status !== 0) {
  console.error(run.stderr || run.stdout || "bun --version failed");
  process.exit(1);
}
// The binary finds its ICU libraries relative to itself (RPATH $ORIGIN/../lib), so it
// has to stay where the platform package put it: link instead of moving.
const dst = path.join(__dirname, "bin", "bun.exe");
const dstx = path.join(__dirname, "bin", "bunx.exe");
for (const p of [dst, dstx]) fs.rmSync(p, { force: true });
fs.symlinkSync(exe, dst);
fs.symlinkSync(exe, dstx);
