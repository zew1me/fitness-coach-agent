// Replay compatibility for legacy Responses items and unsupported files.
// See docs/COMPACTION_DESIGN.md.
import type { AgentInputItem } from "@openai/agents";

function extractFileRef(record: Record<string, unknown>): {
  publicUrl?: string;
  fileId?: string;
} {
  const file = record["file"];
  const out: { publicUrl?: string; fileId?: string } = {};
  if (typeof record["file_url"] === "string")
    out.publicUrl = record["file_url"];
  if (typeof record["file_id"] === "string") out.fileId = record["file_id"];
  if (typeof file === "string") out.publicUrl = file;
  if (file !== null && typeof file === "object") {
    const f = file as Record<string, unknown>;
    if (typeof f["url"] === "string") out.publicUrl = f["url"];
    if (typeof f["id"] === "string") out.fileId = f["id"];
  }
  return out;
}

// Rewrite an `input_file` content part into a text description.  OpenAI cannot
// ingest the activity files athletes attach (.fit/.gpx), and `filename`
// alongside a `file_url`/`file_id` reference is rejected outright.  New history
// is sanitized upstream in `toAgentInputItems`; this defends the model-input and
// compaction paths against any `input_file` already persisted before that fix.
export function unsupportedFileContentToText(part: { type: string }): {
  type: "input_text";
  text: string;
} {
  const record = part as unknown as Record<string, unknown>;
  const { publicUrl, fileId } = extractFileRef(record);
  const filename =
    typeof record["filename"] === "string" && record["filename"].length > 0
      ? (record["filename"] as string)
      : "uploaded file";
  return {
    type: "input_text",
    text:
      `Uploaded file: ${filename}` +
      (publicUrl ? `\npublic_url=${publicUrl}` : "") +
      (fileId ? `\nfile_id=${fileId}` : ""),
  };
}

function withSdkCallId(record: Record<string, unknown>): AgentInputItem {
  const callId = record["callId"] ?? record["call_id"];
  if (typeof callId !== "string") {
    return record as unknown as AgentInputItem;
  }
  const rest = { ...record };
  delete rest["call_id"];
  return { ...rest, callId } as unknown as AgentInputItem;
}

type FunctionItemInfo =
  | { kind: "call"; callId: string; name: string; arguments: string }
  | { kind: "result"; callId: string; output: unknown };

/** Read call correlation and visible content without rewriting the kept items. */
export function functionItemInfo(
  item: AgentInputItem,
): FunctionItemInfo | undefined {
  const record = item as unknown as Record<string, unknown>;
  const callId = record["callId"] ?? record["call_id"];
  if (typeof callId !== "string") return undefined;
  if (record["type"] === "function_call") {
    return {
      kind: "call",
      callId,
      name: typeof record["name"] === "string" ? record["name"] : "tool",
      arguments:
        typeof record["arguments"] === "string" ? record["arguments"] : "",
    };
  }
  if (
    record["type"] === "function_call_result" ||
    record["type"] === "function_call_output"
  ) {
    return { kind: "result", callId, output: record["output"] };
  }
  return undefined;
}

function unreplayableToolOutputMessage(): AgentInputItem {
  return {
    role: "assistant",
    status: "completed",
    content: [
      {
        type: "output_text",
        text:
          "Historical tool output could not be replayed because its call ID is missing. " +
          "The visible chat transcript is preserved separately.",
      },
    ],
  } as AgentInputItem;
}

function toSdkStructuredOutputImage(
  record: Record<string, unknown>,
): Record<string, unknown> | null {
  const imageUrl = record["image_url"];
  const fileId = record["file_id"];
  const image =
    typeof imageUrl === "string"
      ? imageUrl
      : typeof fileId === "string"
        ? { id: fileId }
        : undefined;
  if (image === undefined) return null;
  return {
    type: "input_image",
    image,
    ...(typeof record["detail"] === "string"
      ? { detail: record["detail"] }
      : {}),
  };
}

function toSdkStructuredOutputFile(
  record: Record<string, unknown>,
): Record<string, unknown> {
  const fileUrl = record["file_url"];
  const fileId = record["file_id"];
  const fileData = record["file_data"];
  const file =
    typeof fileId === "string"
      ? { id: fileId }
      : typeof fileUrl === "string"
        ? { url: fileUrl }
        : fileData;
  return {
    // Preserve the raw structured-output discriminator; this is a tool result,
    // not a user attachment bypassing the link-preserving text sanitizer.
    type: record["type"],
    ...(file === undefined ? {} : { file }),
    ...(typeof record["filename"] === "string"
      ? { filename: record["filename"] }
      : {}),
  };
}

const SDK_STRUCTURED_OUTPUT_TYPE_MAP: Record<
  string,
  (record: Record<string, unknown>) => Record<string, unknown> | null
> = {
  input_text: (record) => ({ type: "input_text", text: record["text"] }),
  input_image: toSdkStructuredOutputImage,
  input_file: toSdkStructuredOutputFile,
};

function toSdkStructuredOutputContentPart(
  value: unknown,
): Record<string, unknown> | null {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return (
    SDK_STRUCTURED_OUTPUT_TYPE_MAP[record["type"] as string]?.(record) ?? null
  );
}

// The keys of a raw stored `function_call_output` that `toSdkFunctionCallResultItem`
// consumes into a first-class field of the SDK's `FunctionCallResultItem`. Everything
// *not* listed here is provider-attached metadata and is rehomed into `providerData`
// by `rawFunctionOutputProviderData`. Contains both spellings of the two fields that
// arrive under either — `call_id`/`callId` and `name`/`function_name` — depending on
// whether the row was written from the Responses wire or from an SDK item; listing
// only one spelling would copy the other into `providerData`, and the SDK would then
// re-emit it as a stray snake-cased duplicate alongside the real field.
const RAW_FUNCTION_OUTPUT_KEYS = new Set([
  "type",
  "id",
  "call_id",
  "callId",
  "name",
  "function_name",
  "namespace",
  "status",
  "output",
]);

// The SDK requires a `name` on every `FunctionCallResultItem`, but a raw stored
// `function_call_output` is not guaranteed to carry one — the Responses wire shape
// identifies the call by `call_id` alone. Falling back to the call ID is safe rather
// than cosmetic: converting `function_call_result` back to the wire emits only
// `type`/`id`/`call_id`/`output`/`status` plus snake-cased provider data, so `name`
// is dropped before the request and this fabricated value never reaches the model.
// It exists solely to satisfy the SDK's required-field contract on replay.
function sdkFunctionCallName(
  record: Record<string, unknown>,
  callId: string,
): string {
  if (typeof record["name"] === "string") return record["name"];
  if (typeof record["function_name"] === "string")
    return record["function_name"];
  return callId;
}

function sdkFunctionCallStatus(value: unknown): string {
  return value === "in_progress" ||
    value === "completed" ||
    value === "incomplete"
    ? value
    : "completed";
}

function sdkFunctionCallOutput(value: unknown): unknown {
  if (!Array.isArray(value)) return value;
  return value
    .map(toSdkStructuredOutputContentPart)
    .filter((part): part is Record<string, unknown> => part !== null);
}

// Preserves provider-attached metadata across a compaction replay round-trip.
//
// A stored `function_call_output` row carries whatever the server stamped on it, which
// is an open-ended set — so this is deliberately a *denylist* (the complement of
// `RAW_FUNCTION_OUTPUT_KEYS`) rather than an allowlist of keys we recognise: a field
// nobody has seen yet survives by default instead of being silently dropped. Dropping
// is the real hazard, not a cosmetic one. Converting the resulting item back to the
// wire emits only `type`/`id`/`call_id`/`output`/`status` plus the snake-cased
// `providerData`, so any raw key that is neither consumed into a first-class field nor
// rehomed here is deleted from the history permanently, on the first replay.
//
// Maintenance hazard: the SDK keeps its own near-identical reserved-key list for this
// conversion (`type`, `id`, `call_id`, `output`, `status`, `namespace`). Ours is that
// list plus `callId`, `name`, and `function_name`. The two are intentionally not the
// same, so they cannot be kept in sync mechanically — when a new field is consumed in
// `toSdkFunctionCallResultItem`, add it to `RAW_FUNCTION_OUTPUT_KEYS` too, or it will
// be written into `providerData` as well as its own field and round-trip twice.
function rawFunctionOutputProviderData(
  record: Record<string, unknown>,
): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(record).filter(
      ([key]) => !RAW_FUNCTION_OUTPUT_KEYS.has(key),
    ),
  );
}

function toSdkFunctionCallResultItem(
  record: Record<string, unknown>,
): AgentInputItem {
  const callId = record["call_id"] ?? record["callId"];
  if (typeof callId !== "string") return unreplayableToolOutputMessage();

  const providerData = rawFunctionOutputProviderData(record);
  const result: Record<string, unknown> = {
    type: "function_call_result",
    callId,
    name: sdkFunctionCallName(record, callId),
    ...(typeof record["namespace"] === "string"
      ? { namespace: record["namespace"] }
      : {}),
    status: sdkFunctionCallStatus(record["status"]),
    output: sdkFunctionCallOutput(record["output"]),
    ...(Object.keys(providerData).length > 0 ? { providerData } : {}),
  };
  if (typeof record["id"] === "string") result["id"] = record["id"];
  return result as unknown as AgentInputItem;
}

export function prepareFunctionItemForModelInput(
  item: AgentInputItem,
): AgentInputItem {
  if (!("type" in item)) return item;
  const record = item as unknown as Record<string, unknown>;
  const itemType = record["type"];
  if (itemType === "function_call" || itemType === "function_call_result") {
    return withSdkCallId(record);
  }
  if (itemType === "function_call_output") {
    return toSdkFunctionCallResultItem(record);
  }
  return item;
}

// Self-heals rows poisoned by a prior compaction bug that sent both `input`
// and `previous_response_id` to `responses.compact`, causing the server to
// splice a second, re-minted copy of the conversation onto the stored
// history. Both copies can share the same
// provider-assigned `id` on items the server passed through unchanged, which
// the Responses API rejects outright ("Duplicate item found with id ...") the
// next time that history is replayed. Keeps the first occurrence of each id;
// id-less items (never round-tripped through the model) always pass through.
export function dedupeItemsById(items: AgentInputItem[]): AgentInputItem[] {
  const seenIds = new Set<string>();
  return items.filter((item) => {
    const id = (item as unknown as Record<string, unknown>)["id"];
    if (typeof id !== "string") return true;
    if (seenIds.has(id)) return false;
    seenIds.add(id);
    return true;
  });
}
