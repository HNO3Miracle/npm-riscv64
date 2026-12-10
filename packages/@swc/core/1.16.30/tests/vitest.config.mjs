// vitest configuration for upstream's packages/core/__tests__ (see commands/test).
//
// Upstream runs these files with rstest, which bundles through rspack - and rspack has
// no riscv64 binding, so on this CPU it cannot run at all. The files use jest-style
// globals (it, expect, describe) and inline snapshots, which vitest provides with
// `globals: true`; the include list is rstest.config.ts's "unit tests" project. The
// e2e project (Wasm plugins) is left out: this build has no plugin feature (.stat).
//
// The package under test stays external to the runner, so `require("..")` in a test
// goes through node exactly as it does for a consumer, and binding.js loads the
// platform package with node's own require.
//
// tests/package.json pins esbuild through "overrides" for the same registry reason
// as the rolldown recipe (0.28.1 is served as a three-file tarball).
export default {
  resolve: { preserveSymlinks: true },
  test: {
    globals: true,
    include: [
      "__tests__/**/*.[jt]s?(x)",
      "__tests__/**/*.m[jt]s?(x)",
    ],
    testTimeout: 60000,
    hookTimeout: 60000,
    // Node semantics for a default import of CommonJS: the whole module.exports.
    // plugin_test.mjs relies on it (`import Visitor from "../Visitor"`, then
    // `Visitor.default`); vitest's default interop would hand it exports.default.
    deps: { interopDefault: false },
    server: { deps: { external: [/^@swc\//, /swc-core-under-test/] } },
  },
};
