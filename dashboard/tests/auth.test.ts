import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { NextRequest } from "next/server";

import {
  parseBasicHeader,
  readAuthConfig,
  unauthorizedResponse,
  unconfiguredResponse,
  verifyBasicAuthorization,
  type AuthConfig,
} from "@/lib/auth/basic-auth";
import { middleware } from "@/middleware";

// Local test credentials only. They are not real and are never used outside tests.
const CONFIG: AuthConfig = { username: "test-operator", password: "local-test-password-123" };

const basic = (user: string, password: string) => `Basic ${Buffer.from(`${user}:${password}`, "utf8").toString("base64")}`;

describe("basic auth configuration", () => {
  it("fails closed when credentials are absent", () => {
    expect(readAuthConfig({})).toEqual({ status: "missing" });
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_USER: "u" })).toEqual({ status: "missing" });
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_PASSWORD: "local-test-password-123" })).toEqual({ status: "missing" });
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_USER: "", FOUNDRY_DASHBOARD_PASSWORD: "local-test-password-123" })).toEqual({
      status: "missing",
    });
  });

  it("rejects weak or malformed configuration", () => {
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_USER: "u", FOUNDRY_DASHBOARD_PASSWORD: "short" }).status).toBe("invalid");
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_USER: "a:b", FOUNDRY_DASHBOARD_PASSWORD: "local-test-password-123" }).status).toBe("invalid");
    expect(readAuthConfig({ FOUNDRY_DASHBOARD_USER: "a\nb", FOUNDRY_DASHBOARD_PASSWORD: "local-test-password-123" }).status).toBe("invalid");
  });

  it("accepts valid configuration, including a colon inside the password", () => {
    expect(
      readAuthConfig({ FOUNDRY_DASHBOARD_USER: "operator", FOUNDRY_DASHBOARD_PASSWORD: "pass:with:colons-123" }),
    ).toEqual({ status: "configured", config: { username: "operator", password: "pass:with:colons-123" } });
  });

  it("has no hardcoded or default credential", () => {
    expect(readAuthConfig({})).not.toEqual(expect.objectContaining({ status: "configured" }));
  });
});

describe("basic auth header parsing", () => {
  it("decodes well-formed credentials", () => {
    expect(parseBasicHeader(basic("u", "p:w"))).toEqual({ username: "u", password: "p:w" });
  });

  it.each([
    ["missing header", null],
    ["empty header", ""],
    ["wrong scheme", "Bearer abc"],
    ["lowercase scheme", `basic ${Buffer.from("u:p").toString("base64")}`],
    ["non-base64 characters", "Basic not*base64!"],
    ["no colon after decoding", `Basic ${Buffer.from("nocolon").toString("base64")}`],
    ["invalid UTF-8 payload", `Basic ${Buffer.from([0xff, 0xfe, 0x3a]).toString("base64")}`],
    ["oversized header", `Basic ${"A".repeat(2000)}`],
    ["header injection attempt", "Basic dTpw\r\nX-Injected: 1"],
  ])("rejects %s", (_name, header) => {
    expect(parseBasicHeader(header)).toBeNull();
  });
});

describe("basic auth verification", () => {
  it("accepts the configured credentials", async () => {
    await expect(verifyBasicAuthorization(basic(CONFIG.username, CONFIG.password), CONFIG)).resolves.toBe(true);
  });

  it("accepts credentials at the configured length limits", async () => {
    const config = { username: "u".repeat(128), password: "p".repeat(256) };
    await expect(verifyBasicAuthorization(basic(config.username, config.password), config)).resolves.toBe(true);
  });

  it("rejects wrong passwords, wrong users and prefixes or suffixes of the secret", async () => {
    await expect(verifyBasicAuthorization(basic(CONFIG.username, "wrong-password-123"), CONFIG)).resolves.toBe(false);
    await expect(verifyBasicAuthorization(basic("someone-else", CONFIG.password), CONFIG)).resolves.toBe(false);
    await expect(verifyBasicAuthorization(basic(CONFIG.username, CONFIG.password.slice(0, -1)), CONFIG)).resolves.toBe(false);
    await expect(verifyBasicAuthorization(basic(CONFIG.username, `${CONFIG.password}x`), CONFIG)).resolves.toBe(false);
  });

  it("rejects absent, malformed and empty credentials", async () => {
    await expect(verifyBasicAuthorization(null, CONFIG)).resolves.toBe(false);
    await expect(verifyBasicAuthorization("Basic !!!", CONFIG)).resolves.toBe(false);
    await expect(verifyBasicAuthorization(basic("", ""), CONFIG)).resolves.toBe(false);
  });

  it("denies everything when no configuration is present", async () => {
    await expect(verifyBasicAuthorization(basic(CONFIG.username, CONFIG.password), null)).resolves.toBe(false);
  });
});

describe("generic auth responses", () => {
  it("challenges with 401 and no-store headers, revealing nothing", async () => {
    const response = unauthorizedResponse();
    expect(response.status).toBe(401);
    expect(response.headers.get("WWW-Authenticate")).toContain("Basic");
    expect(response.headers.get("Cache-Control")).toContain("no-store");
    expect(await response.text()).toBe("Authentication required.");
  });

  it("fails closed with 503 when unconfigured, with a generic message", async () => {
    const response = unconfiguredResponse();
    expect(response.status).toBe(503);
    expect(await response.text()).not.toMatch(/FOUNDRY|env|password/i);
  });
});

describe("middleware", () => {
  const original = { user: process.env.FOUNDRY_DASHBOARD_USER, password: process.env.FOUNDRY_DASHBOARD_PASSWORD };

  beforeEach(() => {
    process.env.FOUNDRY_DASHBOARD_USER = CONFIG.username;
    process.env.FOUNDRY_DASHBOARD_PASSWORD = CONFIG.password;
  });

  afterEach(() => {
    if (original.user === undefined) delete process.env.FOUNDRY_DASHBOARD_USER;
    else process.env.FOUNDRY_DASHBOARD_USER = original.user;
    if (original.password === undefined) delete process.env.FOUNDRY_DASHBOARD_PASSWORD;
    else process.env.FOUNDRY_DASHBOARD_PASSWORD = original.password;
  });

  const request = (path: string, headers: Record<string, string> = {}) =>
    new NextRequest(`https://dashboard.test${path}`, { headers });

  it("challenges every path without credentials, including the API and page routes", async () => {
    for (const path of ["/", "/performance", "/api/telemetry", "/_next/static/chunk.js"]) {
      const response = await middleware(request(path));
      expect(response.status, path).toBe(401);
    }
  });

  it("passes valid credentials through", async () => {
    const response = await middleware(request("/api/telemetry", { authorization: basic(CONFIG.username, CONFIG.password) }));
    expect(response.status).toBe(200);
    expect(response.headers.get("x-middleware-next")).toBe("1");
  });

  it("denies malformed or attacker-supplied auth headers", async () => {
    for (const header of ["Basic", "Basic ###", "Digest abc", "Basic " + Buffer.from("x").toString("base64")]) {
      const response = await middleware(request("/performance", { authorization: header }));
      expect(response.status, header).toBe(401);
    }
  });

  it("does not trust middleware-subrequest or internal headers as a bypass", async () => {
    const response = await middleware(
      request("/api/telemetry", { "x-middleware-subrequest": "middleware", "x-middleware-next": "1" }),
    );
    expect(response.status).toBe(401);
  });

  it("fails closed with 503 when credentials are not configured", async () => {
    delete process.env.FOUNDRY_DASHBOARD_USER;
    const response = await middleware(request("/performance", { authorization: basic(CONFIG.username, CONFIG.password) }));
    expect(response.status).toBe(503);
  });
});
