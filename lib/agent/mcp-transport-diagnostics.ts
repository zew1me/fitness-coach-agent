import { describeError, type ErrorDetails } from "../error-details";

/**
 * Keeps the cause of an MCP-over-HTTP failure that the Agents SDK throws away (#674).
 *
 * When the endpoint URL has a query string, the SDK replaces a connect or tool-call
 * error with a fixed "credentials were redacted" error and no cause, because the
 * original might echo the URL. Tavily's URL carries its API key that way, so the DNS,
 * TLS, reset or HTTP status behind a failed setup never reached our log, and the SDK's
 * own line read `Error initializing MCP server: object`. Passing {@link fetch} as the
 * server's transport fetch records the latest failed request: a thrown network error,
 * or an HTTP error status. It never alters a request or a response.
 */
export type McpTransportDiagnostics = {
  /** The server's transport fetch: global fetch, observed. */
  fetch: (
    input: string | URL | Request,
    init?: RequestInit,
  ) => Promise<Response>;
  /**
   * Describes `error` with credentials redacted. When the SDK dropped the cause, the
   * latest observed transport failure takes its place.
   */
  describe: (error: unknown) => ErrorDetails;
};

/** A transport response with an HTTP error status, kept as an error for the log. */
export class McpHttpStatusError extends Error {
  readonly status: number;

  constructor(method: string, status: number, statusText: string) {
    super(
      `${method} returned HTTP ${status}${statusText ? ` ${statusText}` : ""}`,
    );
    this.name = "McpHttpStatusError";
    this.status = status;
  }
}

export function createMcpTransportDiagnostics(
  endpoint: string,
): McpTransportDiagnostics {
  const secrets = querySecrets(endpoint);
  let lastFailure: unknown;
  return {
    async fetch(input, init): Promise<Response> {
      try {
        // Resolved per call, so a fetch installed later (the eval recorder) still
        // sees every request.
        const response = await globalThis.fetch(input, init);
        const method =
          init?.method ?? (input instanceof Request ? input.method : "GET");
        if (!response.ok && !isOptionalMethodRefusal(method, response.status)) {
          lastFailure = new McpHttpStatusError(
            method,
            response.status,
            response.statusText,
          );
        }
        return response;
      } catch (error) {
        lastFailure = error;
        throw error;
      }
    },
    describe(error): ErrorDetails {
      const details = describeError(error, { secrets });
      if (details.cause !== undefined || lastFailure === undefined) {
        return details;
      }
      return { ...details, cause: describeError(lastFailure, { secrets }) };
    },
  };
}

// The MCP spec lets a server answer 405 to the optional GET event stream and to DELETE
// session termination. Neither fails the connection, so neither may pose as a cause.
function isOptionalMethodRefusal(method: string, status: number): boolean {
  return status === 405 && /^(GET|DELETE)$/i.test(method);
}

function querySecrets(endpoint: string): string[] {
  try {
    return [...new URL(endpoint).searchParams.values()];
  } catch {
    return [];
  }
}
