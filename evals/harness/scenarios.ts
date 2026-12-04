import { readdir, readFile } from "node:fs/promises";
import path from "node:path";

import { parse as parseYaml } from "yaml";

import { scenarioSchema, type Scenario } from "./schema";

export class ScenarioFileError extends Error {}

export function parseScenario(text: string, file: string): Scenario {
  const parsed = scenarioSchema.safeParse(parseYaml(text));
  if (!parsed.success) {
    throw new ScenarioFileError(
      `${file}: ${parsed.error.issues.map((issue) => `${issue.path.join(".") || "(root)"}: ${issue.message}`).join("; ")}`,
    );
  }
  return parsed.data;
}

export async function loadScenarios(scenariosDir: string): Promise<Scenario[]> {
  const files = (await readdir(scenariosDir, { recursive: true }))
    .filter((file) => file.endsWith(".yaml"))
    .sort();
  const parsed = await Promise.all(
    files.map(async (file) => {
      const fullPath = path.join(scenariosDir, file);
      return {
        fullPath,
        scenario: parseScenario(await readFile(fullPath, "utf8"), fullPath),
      };
    }),
  );
  const scenarios: Scenario[] = [];
  const seen = new Map<string, string>();
  for (const { fullPath, scenario } of parsed) {
    const earlier = seen.get(scenario.id);
    if (earlier) {
      throw new ScenarioFileError(
        `${fullPath}: scenario id "${scenario.id}" is already used by ${earlier}`,
      );
    }
    seen.set(scenario.id, fullPath);
    scenarios.push(scenario);
  }
  return scenarios;
}

export type ScenarioFilter = {
  goldenSets: string[];
  ids: string[];
  tags: string[];
};

/** Keeps scenarios matching every non-empty filter; an id filter also matches a prefix. */
export function filterScenarios(
  scenarios: Scenario[],
  filter: ScenarioFilter,
): Scenario[] {
  const goldenSets = new Set(filter.goldenSets);
  const tags = new Set(filter.tags);
  return scenarios.filter(
    (scenario) =>
      (filter.ids.length === 0 ||
        filter.ids.some(
          (id) => scenario.id === id || scenario.id.startsWith(`${id}/`),
        )) &&
      (goldenSets.size === 0 || goldenSets.has(scenario.golden_set)) &&
      (tags.size === 0 || scenario.tags.some((tag) => tags.has(tag))),
  );
}
