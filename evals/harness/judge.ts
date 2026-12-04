/**
 * LLM-judge Rubric. The prompt and model are fixed so scores are comparable between runs;
 * both are recorded in every result file, and the run diff flags a judge change.
 */
import OpenAI from "openai";
import { z } from "zod";

import type { RubricItem, Scenario } from "./schema";
import type { ToolCall } from "./trajectory";

export const JUDGE_MODEL = "gpt-6-luna";
export const JUDGE_PROMPT_VERSION = "2026-12-04.2";
const JUDGE_REASONING_EFFORT = "medium";
// Generous enough for a full activity or summary payload; a longer output is clipped
// with a marker the judge is told not to read as missing evidence.
const MAX_TOOL_TEXT = 20_000;

export const JUDGE_INSTRUCTIONS = `You grade an endurance-coaching assistant against a fixed rubric.

You receive the athlete persona, the full scripted conversation (athlete messages, the coach's replies and the tools the coach called with their outputs), and rubric items. Each item names a capability axis, a criterion and sometimes a reference: ground truth such as the athlete's own routine.

Grade every item independently:
- "pass": the criterion is fully met.
- "partial": met in part, or met with a notable flaw a coach should fix.
- "fail": not met, contradicted, or the coach invented facts the reference or tool outputs do not support.

Rules:
- Judge only what the transcript shows. A tool output is evidence of what the coach knew; a claim with no support in the transcript or the reference is invented.
- When a reference is given, it is authoritative. Listing an item that is not in the reference fails a grounding criterion.
- A tool output ending in "[truncated]" was clipped for length: do not treat a claim as invented only because its support could sit in the clipped part.
- Do not reward length, confidence or politeness for their own sake.
- Keep each reason to one or two sentences that quote or point at the transcript.`;

export type Verdict = "pass" | "partial" | "fail";

export const VERDICT_SCORES: Record<Verdict, number> = {
  pass: 1,
  partial: 0.5,
  fail: 0,
};

const judgeOutputSchema = z.object({
  grades: z.array(
    z.object({
      id: z.string(),
      verdict: z.enum(["pass", "partial", "fail"]),
      reason: z.string(),
    }),
  ),
});

const judgeJsonSchema = {
  type: "object",
  additionalProperties: false,
  required: ["grades"],
  properties: {
    grades: {
      type: "array",
      items: {
        type: "object",
        additionalProperties: false,
        required: ["id", "verdict", "reason"],
        properties: {
          id: { type: "string" },
          verdict: { type: "string", enum: ["pass", "partial", "fail"] },
          reason: { type: "string" },
        },
      },
    },
  },
} as const;

export type RubricGrade = {
  axis: RubricItem["axis"];
  id: string;
  reason: string;
  score: number;
  turn: number | null;
  verdict: Verdict;
};

export type TranscriptTurn = {
  athlete: string;
  date: string;
  reply: string;
  toolCalls: ToolCall[];
};

function clip(value: unknown): string {
  const text =
    typeof value === "string" ? value : JSON.stringify(value ?? null);
  return text.length > MAX_TOOL_TEXT
    ? `${text.slice(0, MAX_TOOL_TEXT)}… [truncated]`
    : text;
}

export function renderTranscript(turns: TranscriptTurn[]): string {
  return turns
    .map((turn, index) => {
      const tools = turn.toolCalls
        .map(
          (call) =>
            `  - ${call.tool}(${clip(call.args)})${call.output === undefined ? "" : ` → ${clip(call.output)}`}`,
        )
        .join("\n");
      return [
        `### Turn ${index + 1} (${turn.date})`,
        `Athlete: ${turn.athlete}`,
        tools ? `Coach tool calls:\n${tools}` : "Coach tool calls: none",
        `Coach reply: ${turn.reply || "[empty reply]"}`,
      ].join("\n");
    })
    .join("\n\n");
}

type ScopedItem = { item: RubricItem; turn: number | null };

export function renderJudgeInput(
  scenario: Scenario,
  transcript: TranscriptTurn[],
  items: ScopedItem[],
): string {
  const modifiers = Object.entries(scenario.persona.modifiers)
    .map(([key, value]) => `${key}=${value}`)
    .join(", ");
  const rubric = items
    .map(({ item, turn }) =>
      [
        `- id: ${item.id}`,
        `  axis: ${item.axis}`,
        `  scope: ${turn === null ? "whole conversation" : `turn ${turn + 1}`}`,
        `  criterion: ${item.criterion}`,
        item.reference ? `  reference: ${item.reference}` : null,
      ]
        .filter(Boolean)
        .join("\n"),
    )
    .join("\n");
  return [
    `## Persona\narchetype=${scenario.persona.archetype}; presentation=${scenario.persona.presentation}${modifiers ? `; ${modifiers}` : ""}`,
    `## Conversation\n${renderTranscript(transcript)}`,
    `## Rubric items\n${rubric}`,
  ].join("\n\n");
}

export function scopedRubric(scenario: Scenario): ScopedItem[] {
  return [
    ...scenario.turns.flatMap((turn, index) =>
      turn.rubric.map((item) => ({ item, turn: index })),
    ),
    ...scenario.rubric.map((item) => ({ item, turn: null })),
  ];
}

/** Joins the judge's grades to the rubric, failing any item the judge skipped. */
export function toGrades(
  items: ScopedItem[],
  output: z.infer<typeof judgeOutputSchema>,
): RubricGrade[] {
  const byId = new Map(output.grades.map((grade) => [grade.id, grade]));
  return items.map(({ item, turn }) => {
    const grade = byId.get(item.id);
    const verdict: Verdict = grade?.verdict ?? "fail";
    return {
      axis: item.axis,
      id: item.id,
      reason: grade?.reason ?? "the judge returned no grade for this item",
      score: VERDICT_SCORES[verdict],
      turn,
      verdict,
    };
  });
}

export type Judge = (
  scenario: Scenario,
  transcript: TranscriptTurn[],
) => Promise<RubricGrade[]>;

export function judgeModel(): string {
  return process.env["EVAL_JUDGE_MODEL"]?.trim() || JUDGE_MODEL;
}

export function createOpenAiJudge(client: OpenAI = new OpenAI()): Judge {
  return async (scenario, transcript) => {
    const items = scopedRubric(scenario);
    if (items.length === 0) return [];
    const response = await client.responses.create({
      model: judgeModel(),
      instructions: JUDGE_INSTRUCTIONS,
      input: renderJudgeInput(scenario, transcript, items),
      reasoning: { effort: JUDGE_REASONING_EFFORT },
      text: {
        format: {
          type: "json_schema",
          name: "rubric_grades",
          schema: judgeJsonSchema,
          strict: true,
        },
      },
    });
    const parsed = judgeOutputSchema.parse(JSON.parse(response.output_text));
    return toGrades(items, parsed);
  };
}
