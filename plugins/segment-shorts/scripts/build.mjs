import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const EXTERNAL = [
  "react",
  "react-dom",
  "react/jsx-runtime",
  "next",
  "next/link",
  "next/navigation",
  "@movieclaw/theme-sdk",
];

const pluginDir = path.resolve(import.meta.dirname, "..");
const srcDir = path.join(pluginDir, "src");
const themeDir = path.join(pluginDir, "theme");

function resolveEsbuild() {
  const candidates = [
    process.env.ESBUILD_PATH,
    "/tmp/ss-esbuild-tools/node_modules/esbuild",
    path.join(pluginDir, "node_modules/esbuild"),
  ].filter(Boolean);
  const req = createRequire(import.meta.url);
  for (const candidate of candidates) {
    try {
      return req(candidate);
    } catch {
      // try next
    }
  }
  return req("esbuild");
}

async function main() {
  const esbuild = resolveEsbuild();
  fs.mkdirSync(themeDir, { recursive: true });

  const boundaryPlugin = {
    name: "movieclaw-theme-boundary",
    setup(build) {
      build.onResolve({ filter: /.*/ }, (args) => {
        if (args.kind === "entry-point" || args.path.startsWith(".")) {
          return undefined;
        }
        if (EXTERNAL.includes(args.path)) {
          return { path: args.path, external: true };
        }
        return {
          errors: [
            {
              text: `主题只能 import ${EXTERNAL.join(" / ")} 与相对路径（引用了 ${args.path}）`,
            },
          ],
        };
      });
    },
  };

  await esbuild.build({
    entryPoints: [path.join(srcDir, "index.tsx")],
    bundle: true,
    format: "esm",
    platform: "browser",
    target: "es2022",
    jsx: "automatic",
    minify: true,
    legalComments: "none",
    plugins: [boundaryPlugin],
    outfile: path.join(themeDir, "index.js"),
    logLevel: "warning",
  });

  const cssSrc = path.join(srcDir, "theme.css");
  const cssOut = path.join(themeDir, "theme.css");
  fs.copyFileSync(cssSrc, cssOut);

  const jsSize = fs.statSync(path.join(themeDir, "index.js")).size;
  const cssSize = fs.statSync(cssOut).size;
  console.log(`Built segment-shorts theme: index.js (${jsSize} B), theme.css (${cssSize} B)`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
