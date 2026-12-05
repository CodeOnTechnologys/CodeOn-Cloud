// Copies pinned third-party browser bundles into backend/static/vendor so
// pages load only same-origin scripts (CSP: script-src 'self').
import { copyFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const out = join(root, "backend", "static", "vendor");
mkdirSync(out, { recursive: true });

const files = {
  "alpine-csp.min.js": "node_modules/@alpinejs/csp/dist/cdn.min.js",
  "htmx.min.js": "node_modules/htmx.org/dist/htmx.min.js",
  "chart.umd.js": "node_modules/chart.js/dist/chart.umd.js",
  "lucide.min.js": "node_modules/lucide/dist/umd/lucide.min.js",
};
for (const [name, src] of Object.entries(files)) {
  copyFileSync(join(root, src), join(out, name));
  console.log(`vendored ${name}`);
}
