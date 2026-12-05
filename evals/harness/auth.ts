/**
 * Mints the bearer token a seeded athlete's coach turn runs with.
 *
 * It mirrors backend/services/auth.py `_issue_access_token`: HS256 over APP_JWT_SECRET,
 * audience `${APP_BASE_URL}/api/mcp`, and `jti` naming a live oauth_grants row. The
 * harness generates the secret and seeds the grant itself, so no login flow is needed.
 */
import { createHmac } from "node:crypto";

// The browser token's full scope set: evals exercise every coach tool.
export const ATHLETE_SCOPES = [
  "metrics:write",
  "plans:read",
  "plans:write",
  "profile:read",
  "profile:write",
];

const TOKEN_TTL_SECONDS = 60 * 60;
// PyJWT rejects an `iat` ahead of the server clock; backdating absorbs the small skew
// between the harness and backend clocks, which are shifted to the same instant.
const IAT_BACKDATE_SECONDS = 60;

function base64url(input: string | Buffer): string {
  return Buffer.from(input).toString("base64url");
}

export function mintAccessToken(options: {
  appBaseUrl: string;
  grantId: string;
  now: Date;
  scopes: string[];
  secret: string;
  userId: string;
}): string {
  const issuedAt =
    Math.floor(options.now.getTime() / 1000) - IAT_BACKDATE_SECONDS;
  const header = base64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = base64url(
    JSON.stringify({
      sub: options.userId,
      aud: `${options.appBaseUrl}/api/mcp`,
      azp: options.appBaseUrl,
      scope: options.scopes.join(" "),
      iat: issuedAt,
      exp: issuedAt + TOKEN_TTL_SECONDS,
      jti: options.grantId,
    }),
  );
  const signature = createHmac("sha256", options.secret)
    .update(`${header}.${payload}`)
    .digest("base64url");
  return `${header}.${payload}.${signature}`;
}
