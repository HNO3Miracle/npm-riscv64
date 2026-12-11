// The app is installed into a scratch directory without a lockfile; pinning the root
// keeps Turbopack from adopting a lockfile it finds further up (it warns and then
// treats that directory as the project root).
export default {
  turbopack: { root: import.meta.dirname },
};
