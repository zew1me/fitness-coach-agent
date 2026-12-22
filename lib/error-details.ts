/**
 * Log-safe descriptions of thrown values (#674).
 *
 * The Agents SDK logs some failures as `typeof error`, which prints `object` and hides
 * the cause, because the error might carry model or tool data. Logging the raw error
 * instead could leak credentials that appear in its message or properties: a Tavily MCP
 * URL carries its API key as a query parameter, and Bun's fetch errors keep the request
 * URL. {@link describeError} keeps only what identifies the failure (name, message,
 * code, HTTP status and the cause chain) and redacts credentials from each of them.
 */

export type ErrorDetails = {
  name: string;
  message: string;
  code?: string | number;
  status?: number;
  cause?: ErrorDetails;
};

export type DescribeErrorOptions = {
  /** Exact values to redact wherever they appear, such as the API key in use. */
  secrets?: ReadonlyArray<string | undefined>;
};

const REDACTED = "[redacted]";
// A network failure nests at most a few levels (fetch → socket → syscall); the cap
// only guards against pathological chains.
const MAX_CAUSE_DEPTH = 4;
const MAX_TEXT_LENGTH = 500;
// Shorter "secrets" would redact ordinary words out of the message.
const MIN_SECRET_LENGTH = 6;

const CREDENTIAL_PATTERNS: ReadonlyArray<readonly [RegExp, string]> = [
  // URL userinfo (https://user:password@host), through the authority's last `@`, so a
  // raw `@` inside the password is redacted too. `/`, `?` and `#` end the authority,
  // so an `@` in a path, query or fragment is never mistaken for userinfo.
  [/(\bhttps?:\/\/)[^\s/?#"'<>]+@/gi, `$1${REDACTED}@`],
  // Query strings and fragments, which can carry API keys (Tavily's MCP URL does).
  [/(\bhttps?:\/\/[^\s?#"'<>]+)[?#][^\s"'<>]*/gi, `$1?${REDACTED}`],
  [/\b(Bearer|Basic)\s+[\w.~+/=-]+/gi, `$1 ${REDACTED}`],
  [
    /\b((?:tavilyApiKey|api[_-]?key|key|token|secret|password)=)[^&\s"']+/gi,
    `$1${REDACTED}`,
  ],
  // OpenAI and Tavily API keys outside a URL.
  [/\b(?:sk|tvly)-[\w-]{6,}/g, REDACTED],
];

/** Removes credentials from free text: the given secrets, then known credential shapes. */
export function redactCredentials(
  text: string,
  secrets: ReadonlyArray<string | undefined> = [],
): string {
  let redacted = text;
  for (const secret of secrets) {
    if (secret !== undefined && secret.length >= MIN_SECRET_LENGTH) {
      redacted = redacted.split(secret).join(REDACTED);
    }
  }
  for (const [pattern, replacement] of CREDENTIAL_PATTERNS) {
    redacted = redacted.replace(pattern, replacement);
  }
  return redacted;
}

/** The name, message, code, status and cause chain of `error`, credentials redacted. */
export function describeError(
  error: unknown,
  options: DescribeErrorOptions = {},
): ErrorDetails {
  // Redact before truncating, so a cut can never leave half a secret behind.
  const clean = (text: string): string =>
    truncate(redactCredentials(text, options.secrets));
  return describe(error, clean, 0, new Set());
}

function describe(
  value: unknown,
  clean: (text: string) => string,
  depth: number,
  seen: Set<object>,
): ErrorDetails {
  if (typeof value !== "object" || value === null) {
    return { name: typeof value, message: clean(String(value)) };
  }
  seen.add(value);
  const details: ErrorDetails = {
    name: clean(readString(value, "name") ?? constructorName(value)),
    message: clean(readString(value, "message") ?? ""),
    ...codeAndStatus(value, clean),
  };
  const cause = readProperty(value, "cause");
  if (
    cause !== undefined &&
    depth < MAX_CAUSE_DEPTH &&
    !seenObject(seen, cause)
  ) {
    details.cause = describe(cause, clean, depth + 1, seen);
  }
  return details;
}

function codeAndStatus(
  value: object,
  clean: (text: string) => string,
): Pick<ErrorDetails, "code" | "status"> {
  const code = readProperty(value, "code");
  const status = readProperty(value, "status");
  return {
    ...(typeof code === "string" ? { code: clean(code) } : {}),
    ...(typeof code === "number" ? { code } : {}),
    ...(typeof status === "number" ? { status } : {}),
  };
}

function seenObject(seen: Set<object>, value: unknown): boolean {
  return typeof value === "object" && value !== null && seen.has(value);
}

// Errors can expose throwing getters (some DOMException and proxy shapes do), and a
// description must never throw from inside a catch block.
function readProperty(value: object, key: string): unknown {
  try {
    return (value as Record<string, unknown>)[key];
  } catch {
    return undefined;
  }
}

function readString(value: object, key: string): string | undefined {
  const property = readProperty(value, key);
  return typeof property === "string" ? property : undefined;
}

function constructorName(value: object): string {
  const constructor = readProperty(value, "constructor");
  const name =
    typeof constructor === "function"
      ? readProperty(constructor, "name")
      : undefined;
  return typeof name === "string" && name.length > 0 ? name : "Object";
}

function truncate(text: string): string {
  return text.length > MAX_TEXT_LENGTH
    ? `${text.slice(0, MAX_TEXT_LENGTH)}… (${text.length - MAX_TEXT_LENGTH} more chars)`
    : text;
}
