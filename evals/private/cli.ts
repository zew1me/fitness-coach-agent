/**
 * Entry point for `bun run eval:private` (#612). The logic is in `commands.ts`; run
 * `bun run eval:private -- --help` for usage.
 */
import path from "node:path";

import { runCli } from "./commands";
import { createR2ObjectStore } from "./s3";

process.exitCode = await runCli(process.argv.slice(2), {
  createStore: createR2ObjectStore,
  env: process.env,
  error: (line) => console.error(line),
  print: (line) => process.stdout.write(`${line}\n`),
  repoRoot: path.resolve(import.meta.dirname, "..", ".."),
});
