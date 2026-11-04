import { describe, expect, it, vi } from "vitest";

import {
  PasswordAuthClient,
  PasswordRateLimitedError,
} from "./passwordAuth";
import type { ApiError } from "@/lib/errors";

/**
 * Wire gate for `POST /api/auth/password` (ME-080 follow-up, the settings
 * «Безопасность» form): 204 no body on success; refusals keep the server's
 * human `detail`; the 429 verdict carries the server's Retry-After SECONDS
 * (the raw-fetch reason — requestJson hides headers). The session leg
 * requires current_password; the token-recovery leg omits it — both are
 * just body shapes here, the server rules.
 */

const PASSWORD_URL = "/api/auth/password";

function makeClient(responses: Response[]) {
  const calls: Array<{ url: string; init: RequestInit }> = [];
  const queue = [...responses];
  const fetchImpl = vi.fn(async (url: string | URL, init: RequestInit = {}) => {
    calls.push({ url: String(url), init });
    return queue.length > 1 ? (queue.shift() as Response) : queue[0];
  }) as unknown as typeof fetch;
  return { client: new PasswordAuthClient({ fetchImpl }), calls };
}

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const noContent = () => new Response(null, { status: 204 });

describe("PasswordAuthClient.setPassword (POST /auth/password)", () => {
  it("204 resolves; the body carries new_password, optional username and current_password", async () => {
    const { client, calls } = makeClient([noContent()]);
    await client.setPassword({
      username: "abyss",
      newPassword: "parol-nadezhnyy-123",
      currentPassword: "staryy-parol-123",
    });
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe(PASSWORD_URL);
    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].init.headers).toMatchObject({ "Content-Type": "application/json" });
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      username: "abyss",
      new_password: "parol-nadezhnyy-123",
      current_password: "staryy-parol-123",
    });
  });

  it("empty username is OMITTED (the session leg infers the account); absent current too", async () => {
    const { client, calls } = makeClient([noContent()]);
    await client.setPassword({ username: "   ", newPassword: "parol-nadezhnyy-123" });
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      new_password: "parol-nadezhnyy-123",
    });
  });

  it("401 keeps the server's human detail as the error message", async () => {
    const { client } = makeClient([
      new Response(JSON.stringify({ detail: "current password mismatch" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      }),
    ]);
    await expect(
      client.setPassword({ username: "abyss", newPassword: "parol-nadezhnyy-123", currentPassword: "x".repeat(8) }),
    ).rejects.toMatchObject({ status: 401, message: "current password mismatch" });
  });

  it("the same 403 for a non-owner AND an unknown account rides the server detail (no oracle)", async () => {
    const { client } = makeClient([
      new Response(JSON.stringify({ detail: "password recovery is owner-only" }), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      }),
    ]);
    await expect(
      client.setPassword({ username: "who-is-this", newPassword: "parol-nadezhnyy-123" }),
    ).rejects.toMatchObject({ status: 403, message: "password recovery is owner-only" });
  });

  it("429 becomes PasswordRateLimitedError with the parsed Retry-After seconds", async () => {
    const { client } = makeClient([
      new Response(null, { status: 429, headers: { "Retry-After": "30" } }),
    ]);
    const error = await client
      .setPassword({ username: "abyss", newPassword: "parol-nadezhnyy-123" })
      .catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(PasswordRateLimitedError);
    expect((error as PasswordRateLimitedError).retryAfterSeconds).toBe(30);
    expect((error as ApiError).status).toBe(429);
  });

  it("a garbage/absent Retry-After degrades to null (the form falls back to its default wait)", async () => {
    const { client } = makeClient([
      new Response(null, { status: 429, headers: { "Retry-After": "soon" } }),
      new Response(null, { status: 429 }),
    ]);
    const first = await client
      .setPassword({ newPassword: "parol-nadezhnyy-123" })
      .catch((caught: unknown) => caught);
    const second = await client
      .setPassword({ newPassword: "parol-nadezhnyy-123" })
      .catch((caught: unknown) => caught);
    expect((first as PasswordRateLimitedError).retryAfterSeconds).toBeNull();
    expect((second as PasswordRateLimitedError).retryAfterSeconds).toBeNull();
  });

  it("a non-JSON refusal still throws an honest status ApiError", async () => {
    const { client } = makeClient([new Response("gateway noise", { status: 502 })]);
    await expect(
      client.setPassword({ newPassword: "parol-nadezhnyy-123" }),
    ).rejects.toMatchObject({ status: 502 });
  });
});

// --- auth-recovery-codes (cycle 5): the recovery-code login leg + the
// generate/status endpoints. The ONE-credential rule is the contract here:
// `{username, recovery_code}` and nothing else — the server 422s both or
// neither, so the wire client must never compose the two shapes.

describe("PasswordAuthClient.loginWithRecoveryCode (recovery leg of POST /auth/login)", () => {
  it("posts EXACTLY ONE credential: {username, recovery_code}, never a password key", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ ok: true, username: "abyss", role: "owner" }),
    ]);
    await client.loginWithRecoveryCode("abyss", "ab3d-9k2m-h4j6");
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe("/api/auth/login");
    expect(calls[0].init.method).toBe("POST");
    const body = JSON.parse(String(calls[0].init.body)) as Record<string, unknown>;
    expect(body).toEqual({ username: "abyss", recovery_code: "ab3d-9k2m-h4j6" });
    expect("password" in body).toBe(false);
  });

  it("the same 200 shape as the password leg (the session cookie rides the response)", async () => {
    const { client } = makeClient([
      jsonResponse({ ok: true, username: "abyss", role: "owner" }),
    ]);
    await expect(client.loginWithRecoveryCode("abyss", "ab3d-9k2m-h4j6")).resolves.toEqual({
      ok: true,
      username: "abyss",
      role: "owner",
    });
  });

  it("a neutral 401 keeps the server's detail (wrong/used/malformed are indistinguishable)", async () => {
    const { client } = makeClient([
      jsonResponse({ detail: "authentication failed" }, 401),
    ]);
    await expect(client.loginWithRecoveryCode("abyss", "wrong-code-here")).rejects.toMatchObject({
      status: 401,
      message: "authentication failed",
    });
  });
});

describe("PasswordAuthClient.generateRecoveryCodes (POST /auth/recovery-codes)", () => {
  const codesBody = {
    codes: ["ab3d-9k2m-h4j6"],
    generated_at: "2026-11-04T12:00:00+00:00",
  };

  it("200 parses {codes, generated_at}; the session leg omits the username (self)", async () => {
    const { client, calls } = makeClient([jsonResponse(codesBody)]);
    await expect(client.generateRecoveryCodes({ password: "tekushchiy-parol-123" })).resolves.toEqual(codesBody);
    expect(JSON.parse(String(calls[0].init.body))).toEqual({ password: "tekushchiy-parol-123" });
  });

  it("the ui-token leg names the target; blank input is OMITTED (the setPassword rule)", async () => {
    const { client, calls } = makeClient([jsonResponse(codesBody), jsonResponse(codesBody)]);
    await client.generateRecoveryCodes({ password: "p".repeat(8), username: "abyss" });
    await client.generateRecoveryCodes({ password: "p".repeat(8), username: "   " });
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      username: "abyss",
      password: "p".repeat(8),
    });
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ password: "p".repeat(8) });
  });

  it("a wrong re-auth password answers 401 with the server's human detail", async () => {
    const { client } = makeClient([
      jsonResponse({ detail: "re-authentication failed" }, 401),
    ]);
    await expect(
      client.generateRecoveryCodes({ password: "ne-tot-parol-123" }),
    ).rejects.toMatchObject({ status: 401, message: "re-authentication failed" });
  });

  it("429 becomes PasswordRateLimitedError with the parsed Retry-After (the shared limiter budget)", async () => {
    const { client } = makeClient([
      new Response(null, { status: 429, headers: { "Retry-After": "45" } }),
    ]);
    const error = await client
      .generateRecoveryCodes({ password: "tekushchiy-parol-123" })
      .catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(PasswordRateLimitedError);
    expect((error as PasswordRateLimitedError).retryAfterSeconds).toBe(45);
  });

  it("a 200 with a non-JSON body (deploy lag: SPA catch-all) is an honest ApiError, not a SyntaxError", async () => {
    const { client } = makeClient([
      new Response("<!doctype html><html><body>spa</body></html>", {
        status: 200,
        headers: { "Content-Type": "text/html" },
      }),
    ]);
    await expect(
      client.generateRecoveryCodes({ password: "tekushchiy-parol-123" }),
    ).rejects.toMatchObject({ status: 200, message: "recovery codes response was not JSON" });
  });

  it("403 keeps the existence-neutral detail (missing name ≡ non-owner ≡ foreign name)", async () => {
    const { client } = makeClient([
      jsonResponse({ detail: "recovery codes are owner-only" }, 403),
    ]);
    await expect(
      client.generateRecoveryCodes({ password: "tekushchiy-parol-123", username: "ghost" }),
    ).rejects.toMatchObject({ status: 403, message: "recovery codes are owner-only" });
  });
});

describe("PasswordAuthClient.recoveryCodesStatus (GET /auth/recovery-codes/status)", () => {
  it("GET without the query on the session leg; parses {generated_at, remaining}", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "2026-11-04T12:00:00+00:00", remaining: 10 }),
    ]);
    await expect(client.recoveryCodesStatus()).resolves.toEqual({
      generated_at: "2026-11-04T12:00:00+00:00",
      remaining: 10,
    });
    expect(calls[0].url).toBe("/api/auth/recovery-codes/status");
    expect(calls[0].init.method).toBe("GET");
  });

  it("the ui-token leg sends ?username= (a required target there)", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
    ]);
    await client.recoveryCodesStatus("abyss");
    expect(calls[0].url).toBe("/api/auth/recovery-codes/status?username=abyss");
  });

  it("blank input ≡ omitted (the session leg infers the account)", async () => {
    const { client, calls } = makeClient([jsonResponse({ generated_at: "", remaining: 0 })]);
    await client.recoveryCodesStatus("   ");
    expect(calls[0].url).toBe("/api/auth/recovery-codes/status");
  });
});
