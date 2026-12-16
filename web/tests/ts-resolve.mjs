// Test-only loader for `npm test`: the app's sources import each other without extensions (bundler style), which
// node's strip-types mode cannot resolve. Changes nothing in the app build.
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    try {
      return nextResolve(specifier, context);
    } catch (e) {
      if (e?.code === "ERR_MODULE_NOT_FOUND" && specifier.startsWith(".") && !/\.[cm]?[jt]sx?$/.test(specifier)) {
        return nextResolve(specifier + ".ts", context);
      }
      throw e;
    }
  },
});
