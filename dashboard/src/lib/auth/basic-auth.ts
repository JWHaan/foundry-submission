// Edge-safe Basic authentication (used by middleware, route handlers and layouts).
// No Node-only or server-only imports: this module runs in the Edge runtime as well.
//
// Environment (server-only, no NEXT_PUBLIC_ prefix):
//   FOUNDRY_DASHBOARD_USER      1-128 characters, no ':' or control characters
//   FOUNDRY_DASHBOARD_PASSWORD  12-256 characters, no control characters
// If either is missing or invalid the dashboard denies every request (fail closed).

export const AUTH_ENV = {
  user: "FOUNDRY_DASHBOARD_USER",
  password: "FOUNDRY_DASHBOARD_PASSWORD",
} as const;

export const REALM = "Foundry dashboard";
const MAX_HEADER_LENGTH = 1024;
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/;
const BASIC_PATTERN = /^Basic ([A-Za-z0-9+/]{1,700}={0,2})$/;

export type AuthConfig = { username: string; password: string };
export type AuthConfigResult =
  | { status: "configured"; config: AuthConfig }
  | { status: "missing" | "invalid" };

export function readAuthConfig(env: Record<string, string | undefined>): AuthConfigResult {
  const username = env[AUTH_ENV.user];
  const password = env[AUTH_ENV.password];
  if (!username || !password) return { status: "missing" };
  if (username.length > 128 || username.includes(":") || CONTROL_CHARS.test(username)) return { status: "invalid" };
  if (password.length < 12 || password.length > 256 || CONTROL_CHARS.test(password)) return { status: "invalid" };
  return { status: "configured", config: { username, password } };
}

const encoder = new TextEncoder();

async function digest(value: string): Promise<Uint8Array> {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value)));
}

/** Compares two equal-length digests without early exit. */
function constantTimeEqual(left: Uint8Array, right: Uint8Array): boolean {
  let difference = left.length ^ right.length;
  const length = Math.max(left.length, right.length);
  for (let index = 0; index < length; index += 1) {
    difference |= (left[index] ?? 0) ^ (right[index] ?? 0);
  }
  return difference === 0;
}

/** Decodes `Basic <base64>` into a username and password, or null when malformed. */
export function parseBasicHeader(headerValue: string | null | undefined): { username: string; password: string } | null {
  if (!headerValue || headerValue.length > MAX_HEADER_LENGTH) return null;
  const match = BASIC_PATTERN.exec(headerValue);
  if (!match?.[1]) return null;
  let decoded: string;
  try {
    const binary = atob(match[1]);
    const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
    decoded = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
  const separator = decoded.indexOf(":");
  if (separator < 0) return null;
  return { username: decoded.slice(0, separator), password: decoded.slice(separator + 1) };
}

/**
 * True only when the Authorization header carries the configured credentials. Both fields are
 * compared as SHA-256 digests with a constant-time comparison, so neither timing nor length of
 * the expected values is revealed.
 */
export async function verifyBasicAuthorization(
  headerValue: string | null | undefined,
  config: AuthConfig | null,
): Promise<boolean> {
  if (!config) return false;
  const parsed = parseBasicHeader(headerValue);
  const expectedUser = await digest(config.username);
  const expectedPassword = await digest(config.password);
  const providedUser = await digest(parsed?.username ?? "");
  const providedPassword = await digest(parsed?.password ?? "");
  const userMatches = constantTimeEqual(expectedUser, providedUser);
  const passwordMatches = constantTimeEqual(expectedPassword, providedPassword);
  return parsed !== null && userMatches && passwordMatches;
}

/** Generic 401 challenge. Carries no details about configuration or the request. */
export function unauthorizedResponse(): Response {
  return new Response("Authentication required.", {
    status: 401,
    headers: {
      "WWW-Authenticate": `Basic realm="${REALM}", charset="UTF-8"`,
      "Cache-Control": "private, no-store, max-age=0",
      "Content-Type": "text/plain; charset=utf-8",
      "X-Robots-Tag": "noindex, nofollow, noarchive",
    },
  });
}

/** Generic 503 used when credentials are not configured. Fails closed without revealing why. */
export function unconfiguredResponse(): Response {
  return new Response("Dashboard access is not configured.", {
    status: 503,
    headers: {
      "Cache-Control": "private, no-store, max-age=0",
      "Content-Type": "text/plain; charset=utf-8",
      "X-Robots-Tag": "noindex, nofollow, noarchive",
    },
  });
}
