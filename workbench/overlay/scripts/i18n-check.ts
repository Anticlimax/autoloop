#!/usr/bin/env node
// @effect-diagnostics nodeBuiltinImport:off globalConsole:off - A one-shot CI check; synchronous Node APIs keep it small.
// Fails when a committed GT catalog drifts from the source: `gt generate --check` would write a
// different en.json, or a locale catalog's keys differ from en.json. Needs no GT credentials or network.
import * as NodeChildProcess from "node:child_process";
import * as NodeFs from "node:fs";
import * as NodeOs from "node:os";
import * as NodePath from "node:path";

import webConfig from "../apps/web/gt.config.json" with { type: "json" };
import retiredUpstreamMessages from "../apps/web/src/i18n/retiredUpstreamMessages.json" with { type: "json" };

const WEB_APP = "apps/web";
const APPS = [WEB_APP, "apps/mobile", "apps/desktop"];
const root = NodePath.resolve(import.meta.dirname, "..");

function checkCatalogs(app: string, configPath?: string): boolean {
  // The gt CLI runs through Node because the `.bin/gt` shim is a shell script Windows cannot spawn.
  const gt = NodeChildProcess.spawnSync(
    process.execPath,
    [
      "node_modules/gt/bin/main.js",
      "generate",
      "--check",
      ...(configPath ? ["--config", configPath] : []),
    ],
    { cwd: NodePath.join(root, app), encoding: "utf8" },
  );
  if (gt.error) throw gt.error;
  if (gt.status === 0) return true;
  console.error(`${app}: catalog validation failed\n${gt.stdout}${gt.stderr}`);
  return false;
}

function readCatalog(path: string): Record<string, unknown> {
  const catalog: unknown = JSON.parse(NodeFs.readFileSync(path, "utf8"));
  if (catalog === null || typeof catalog !== "object" || Array.isArray(catalog)) {
    throw new Error(`${NodePath.relative(root, path)} must be a JSON object.`);
  }
  return catalog as Record<string, unknown>;
}

function checkWebCatalogs(): boolean {
  const appDir = NodePath.join(root, WEB_APP);
  const scratch = NodeFs.mkdtempSync(NodePath.join(NodeOs.tmpdir(), "t3-i18n-"));
  try {
    for (const locale of new Set([webConfig.defaultLocale, ...webConfig.locales])) {
      const base = readCatalog(
        NodePath.join(appDir, webConfig.files.gt.output.replace("[locale]", locale)),
      );
      const addition = readCatalog(NodePath.join(appDir, "src/i18n/autoloop", `${locale}.json`));
      const duplicate = Object.keys(addition).filter((key) => Object.hasOwn(base, key));
      if (duplicate.length > 0) {
        throw new Error(
          `${locale} catalog keys appear in both directories: ${duplicate.join(", ")}.`,
        );
      }
      const catalog = { ...base, ...addition };
      for (const key of Object.keys(retiredUpstreamMessages)) delete catalog[key];
      NodeFs.writeFileSync(NodePath.join(scratch, `${locale}.json`), JSON.stringify(catalog));
    }
    const configPath = NodePath.join(scratch, "gt.config.json");
    NodeFs.writeFileSync(
      configPath,
      JSON.stringify({
        ...webConfig,
        files: { ...webConfig.files, gt: { output: NodePath.join(scratch, "[locale].json") } },
      }),
    );
    return checkCatalogs(WEB_APP, configPath);
  } finally {
    NodeFs.rmSync(scratch, { recursive: true, force: true });
  }
}

let failed = false;
const passedApps: string[] = [];
for (const app of APPS) {
  try {
    const passed = app === WEB_APP ? checkWebCatalogs() : checkCatalogs(app);
    if (passed) passedApps.push(app);
    else failed = true;
  } catch (error) {
    failed = true;
    console.error(`${app}: ${error instanceof Error ? error.message : String(error)}`);
  }
}

if (passedApps.length > 0) {
  console.log(`i18n catalogs match the source in ${passedApps.join(", ")}.`);
}
if (failed) {
  console.error(
    "\nFor Web, reconcile src/i18n/translations and src/i18n/autoloop with the source. " +
      "For mobile or desktop, run `vp run i18n:generate` in the app.",
  );
  process.exitCode = 1;
}
