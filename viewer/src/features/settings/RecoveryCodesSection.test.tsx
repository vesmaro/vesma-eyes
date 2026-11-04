// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { useContext } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter } from "react-router";

import { RecoveryCodesSection } from "./RecoveryCodesSection";
import { AuthContext } from "@/features/auth/AuthContext";
import type { AuthContextValue } from "@/features/auth/AuthContext";
import { UiTokenContext } from "@/features/ui-token/UiTokenContext";
import type { UiTokenContextValue } from "@/features/ui-token/UiTokenContext";
import { PasswordAuthClient, PasswordRateLimitedError } from "@/gateway/passwordAuth";
import { ApiError } from "@/lib/errors";
import { I18nProvider } from "@/i18n";
import { ToastProvider } from "@/components/Toast/ToastProvider";
import { ToastContext } from "@/components/Toast/toastContext";
import type { ToastEntry } from "@/components/Toast/toastContext";
import { clearPasswordUser } from "@/features/auth/passwordSession";
import { actUnmount, actWaitUntil } from "@/test/actTools";

/**
 * The settings «Коды восстановления» block (auth-recovery-codes card): the
 * status line (none / generated + remaining), the password-confirmed
 * generation (the inline confirm step, the rotation note), the ONE-SHOT
 * codes surface (10 codes, mono face, warning, copy / download .txt /
 * done), and the leg honesty (session self vs token target vs
 * unavailable). The wire enters through the injected PasswordAuthClient
 * seam (a real client over a stubbed fetch — the parsing stays real).
 */

const mountedRoots: Root[] = [];

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** A REAL PasswordAuthClient over a recorded fetch — the wire contract
 * (exactly one credential, the retry-after parsing) stays under test. */
function makeClient(responses: Response[]): {
  client: PasswordAuthClient;
  calls: Array<{ url: string; method: string; body?: unknown }>;
} {
  const calls: Array<{ url: string; method: string; body?: unknown }> = [];
  const queue = [...responses];
  const fetchImpl = vi.fn(async (url: string | URL, init: RequestInit = {}) => {
    let body: unknown;
    try {
      body = init.body ? JSON.parse(String(init.body)) : undefined;
    } catch {
      body = undefined;
    }
    calls.push({ url: String(url), method: init.method ?? "GET", body });
    return queue.length > 1 ? (queue.shift() as Response) : queue[0];
  }) as unknown as typeof fetch;
  return { client: new PasswordAuthClient({ fetchImpl }), calls };
}

function stubAuth(options: {
  passwordUser?: { username: string; role: "owner" | "member" } | null;
}): AuthContextValue {
  return {
    passwordUser: options.passwordUser ?? null,
  } as unknown as AuthContextValue;
}

function stubUiToken(tokenPresent: boolean): UiTokenContextValue {
  return {
    tokenPresent,
    openLogin: () => undefined,
    runAuthorized: (run: () => Promise<void>) => void run(),
    logout: () => undefined,
    submitToken: () => undefined,
    verifyPending: false,
  } as unknown as UiTokenContextValue;
}

function ToastProbe() {
  const view = useContext(ToastContext);
  if (!view) throw new Error("no ToastProvider above the probe");
  return (
    <ul data-testid="toast-titles">
      {view.entries.map((entry: ToastEntry) => (
        <li key={entry.key}>{entry.title}</li>
      ))}
    </ul>
  );
}

async function mountRecovery(options: {
  passwordUser?: { username: string; role: "owner" | "member" } | null;
  tokenPresent?: boolean;
  client: PasswordAuthClient;
}): Promise<{ container: HTMLElement }> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  mountedRoots.push(root);
  await act(async () => {
    root.render(
      <I18nProvider initialLang="en">
        <AuthContext.Provider value={stubAuth(options)}>
          <UiTokenContext.Provider value={stubUiToken(options.tokenPresent ?? false)}>
            <ToastProvider>
              <MemoryRouter>
                <RecoveryCodesSection client={options.client} />
                <ToastProbe />
              </MemoryRouter>
            </ToastProvider>
          </UiTokenContext.Provider>
        </AuthContext.Provider>
      </I18nProvider>,
    );
  });
  return { container };
}

function button(container: HTMLElement, testId: string): HTMLButtonElement {
  const found = container.querySelector<HTMLButtonElement>(`[data-testid="${testId}"]`);
  if (!found) throw new Error(`button "${testId}" not rendered`);
  return found;
}

async function click(container: HTMLElement, testId: string): Promise<void> {
  await act(async () => {
    button(container, testId).click();
  });
}

async function typeInto(container: HTMLElement, testId: string, value: string): Promise<void> {
  const input = container.querySelector<HTMLInputElement>(`[data-testid="${testId}"]`);
  if (!input) throw new Error(`input "${testId}" not rendered`);
  const proto = Object.getPrototypeOf(input) as HTMLInputElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

const TEN_CODES = [
  "ab3d-9k2m-h4j6",
  "m7n2-q5x8-v1b3",
  "c9d4-e6f8-g2h5",
  "j3k7-l9m2-n4p6",
  "q8r2-t5v7-w9x3",
  "y4z6-a8b2-c5d7",
  "e9f3-g5h7-j2k4",
  "l6m8-n2p4-q6r8",
  "s3t5-v7w9-x2y4",
  "z6a8-b2c4-d6e8",
];

/** A fresh Response per call — a Response body is consumed ONCE; a shared
 * instance would poison every test after its first `response.json()`. */
const okGenerate = () =>
  jsonResponse({
    codes: TEN_CODES,
    generated_at: "2026-11-04T12:00:00+00:00",
  });

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  clearPasswordUser();
});

afterEach(async () => {
  clearPasswordUser();
  for (const root of mountedRoots.splice(0)) {
    await actUnmount(root);
  }
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

describe("RecoveryCodesSection — leg honesty", () => {
  it("no active identity: the unavailable line, NO wire calls, no generate button", async () => {
    const { client, calls } = makeClient([]);
    const { container } = await mountRecovery({ client });
    expect(container.querySelector('[data-testid="recovery-leg-line"]')?.textContent).toContain(
      "unavailable",
    );
    expect(container.querySelector('[data-testid="recovery-generate"]')).toBeNull();
    expect(calls).toHaveLength(0);
  });

  it("the session leg reads its OWN status at mount (no ?username= on the wire)", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(
        container.querySelector('[data-testid="recovery-status"]')?.textContent,
      ).toContain("No codes generated yet.");
      return true;
    }, 2000);
    expect(calls).toHaveLength(1);
    expect(calls[0]?.url).toBe("/api/auth/recovery-codes/status");
    expect(calls[0]?.url.includes("username=")).toBe(false);
  });

  it("an active set paints the stamp + remaining ({{date}} · {{remaining}} interpolated)", async () => {
    const { client } = makeClient([
      jsonResponse({ generated_at: "2026-11-04T12:00:00+00:00", remaining: 7 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      const line = container.querySelector('[data-testid="recovery-status"]')?.textContent ?? "";
      expect(line).toContain("7 left");
      expect(line).toContain("2026");
      return true;
    }, 2000);
  });

  it("a failed status read answers one honest line, not a crash", async () => {
    const { client } = makeClient([new Response(null, { status: 500 })]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(
        container.querySelector('[data-testid="recovery-status"]')?.textContent,
      ).toContain("Could not read the status.");
      return true;
    }, 2000);
  });

  it("the token leg names its target: the username field renders, the status ride waits for it", async () => {
    const { client, calls } = makeClient([]);
    const { container } = await mountRecovery({ client, tokenPresent: true });
    expect(container.querySelector('[data-testid="recovery-username"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
    // No name typed → no status read yet (the server 422s a nameless ui leg).
    expect(calls).toHaveLength(0);
  });

  it("the token leg blur reads the status WITH ?username=", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
    ]);
    const { container } = await mountRecovery({ client, tokenPresent: true });
    await typeInto(container, "recovery-username", "abyss");
    // React maps onBlur to the BUBBLING focusout — a raw blur Event never
    // reaches the handler.
    await act(async () => {
      container
        .querySelector<HTMLInputElement>('[data-testid="recovery-username"]')
        ?.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
    });
    await actWaitUntil(() => {
      expect(calls).toHaveLength(1);
      return true;
    }, 2000);
    expect(calls[0]?.url).toBe("/api/auth/recovery-codes/status?username=abyss");
  });
});

describe("RecoveryCodesSection — password-confirmed generation", () => {
  it("generate opens the inline confirm (password field, autofocused); NO codes before it", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    expect(container.querySelector('[data-testid="recovery-confirm"]')).toBeTruthy();
    expect(container.querySelector('[data-testid="recovery-password"]')).toBeTruthy();
    // No set yet → NO rotation note (nothing will die).
    expect(container.querySelector('[data-testid="recovery-confirm"]')?.textContent).not.toContain(
      "previous codes stop working",
    );
    expect(calls.filter((call) => call.url.endsWith("/auth/recovery-codes"))).toHaveLength(0);
  });

  it("an active set adds the rotation note to the confirm step", async () => {
    const { client } = makeClient([
      jsonResponse({ generated_at: "2026-11-04T12:00:00+00:00", remaining: 10 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(
        container.querySelector('[data-testid="recovery-status"]')?.textContent,
      ).toContain("10 left");
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    expect(
      container.querySelector('[data-testid="recovery-confirm"]')?.textContent,
    ).toContain("previous codes stop working");
  });

  it("cancel closes the confirm without touching the wire", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    await click(container, "recovery-cancel");
    expect(container.querySelector('[data-testid="recovery-confirm"]')).toBeNull();
    expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
    expect(calls.filter((call) => call.method === "POST")).toHaveLength(0);
  });

  it("a wrong re-auth password (401) stays inline: the human verdict + the caret back in the field", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
      jsonResponse({ detail: "re-authentication failed" }, 401),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    await typeInto(container, "recovery-password", "ne-tot-parol-123");
    await click(container, "recovery-confirm-submit");
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="auth-verdict"]')?.textContent).toContain(
        "That password does not match.",
      );
      return true;
    }, 2000);
    // The session leg sends the password ONLY — no username key.
    const posted = calls.find((call) => call.url.endsWith("/auth/recovery-codes"));
    expect(posted?.body).toEqual({ password: "ne-tot-parol-123" });
    expect(document.activeElement?.id).toBe(
      container.querySelector<HTMLInputElement>('[data-testid="recovery-password"]')?.id,
    );
  });

  it("429 speaks the server's Retry-After seconds", async () => {
    const { client } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
      new Response(null, { status: 429, headers: { "Retry-After": "45" } }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    await typeInto(container, "recovery-password", "tekushchiy-parol-123");
    await click(container, "recovery-confirm-submit");
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="auth-verdict"]')?.textContent).toContain(
        "wait 45 s",
      );
      return true;
    }, 2000);
    expect(PasswordRateLimitedError).toBeTruthy();
    expect(ApiError).toBeTruthy();
  });

  it("success mints the ONE-SHOT surface: 10 mono codes, warning, copy/download/done; status refresh reads 10", async () => {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
      okGenerate(),
      jsonResponse({ generated_at: "2026-11-04T12:01:00+00:00", remaining: 10 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    await typeInto(container, "recovery-password", "tekushchiy-parol-123");
    await click(container, "recovery-confirm-submit");
    await actWaitUntil(() => {
      const list = container.querySelector('[data-testid="recovery-codes-list"]');
      expect(list).toBeTruthy();
      return true;
    }, 2000);
    // Exactly ten codes, mono face, hyphen groups intact.
    const rendered = container.querySelectorAll('[data-testid="recovery-codes-list"] code');
    expect(rendered).toHaveLength(10);
    expect(rendered[0]?.textContent).toBe("ab3d-9k2m-h4j6");
    expect(
      container.querySelector('[data-testid="recovery-codes-list"]')?.className.includes("font-mono"),
    ).toBe(true);
    // The one-shot warning is the first thing read.
    expect(
      container.querySelector('[data-testid="recovery-codes-warning"]')?.textContent,
    ).toContain("never show them again");
    // The success toast announces the fresh set while the codes are on
    // screen; the status line itself comes back AFTER the codes are
    // dismissed (the codes surface replaces it — there is nothing to read
    // while the plaintext is up).
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="toast-titles"]')?.textContent).toContain(
        "Codes generated — 10 left",
      );
      return true;
    }, 2000);
    // The refresh round-trip fired right behind the generation.
    expect(calls.filter((call) => call.url.endsWith("/auth/recovery-codes/status"))).toHaveLength(2);
    // The confirm step is gone; the generate button is replaced by the codes.
    expect(container.querySelector('[data-testid="recovery-confirm"]')).toBeNull();
    // «I saved the codes» → the status line is back and reads the fresh set.
    await click(container, "recovery-done");
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-status"]')?.textContent).toContain(
        "10 left",
      );
      return true;
    }, 2000);
    expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
  });

  it("the ui-token leg POSTs the target username alongside the password", async () => {
    const { client, calls } = makeClient([okGenerate()]);
    const { container } = await mountRecovery({ client, tokenPresent: true });
    await typeInto(container, "recovery-username", "abyss");
    await click(container, "recovery-generate");
    await typeInto(container, "recovery-password", "tekushchiy-parol-123");
    await click(container, "recovery-confirm-submit");
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-codes-list"]')).toBeTruthy();
      return true;
    }, 2000);
    const posted = calls.find((call) => call.url.endsWith("/auth/recovery-codes"));
    expect(posted?.body).toEqual({ username: "abyss", password: "tekushchiy-parol-123" });
  });
});

describe("RecoveryCodesSection — the codes leave forever", () => {
  async function mountWithCodes(): Promise<{ container: HTMLElement; calls: Array<{ url: string; method: string; body?: unknown }> }> {
    const { client, calls } = makeClient([
      jsonResponse({ generated_at: "", remaining: 0 }),
      okGenerate(),
      jsonResponse({ generated_at: "2026-11-04T12:01:00+00:00", remaining: 10 }),
    ]);
    const { container } = await mountRecovery({
      client,
      passwordUser: { username: "abyss", role: "owner" },
    });
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
      return true;
    }, 2000);
    await click(container, "recovery-generate");
    await typeInto(container, "recovery-password", "tekushchiy-parol-123");
    await click(container, "recovery-confirm-submit");
    await actWaitUntil(() => {
      expect(container.querySelector('[data-testid="recovery-codes-list"]')).toBeTruthy();
      return true;
    }, 2000);
    return { container, calls };
  }

  it("copy writes ALL codes (newline-joined) and flashes only on a RESOLVED write", async () => {
    const written: string[] = [];
    const writeText = vi.fn(async (text: string) => {
      written.push(text);
    });
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const { container } = await mountWithCodes();
    await click(container, "recovery-copy");
    expect(written).toHaveLength(1);
    expect(written[0]).toBe(TEN_CODES.join("\n"));
    await actWaitUntil(() => {
      expect(
        container.querySelector('[data-testid="recovery-copy-verdict"]')?.textContent,
      ).toContain("Copied.");
      return true;
    }, 2000);
  });

  it("a rejected clipboard write answers the honest failure line (no success flash)", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: vi.fn(async () => Promise.reject(new Error("denied"))) },
    });
    const { container } = await mountWithCodes();
    await click(container, "recovery-copy");
    await actWaitUntil(() => {
      expect(
        container.querySelector('[data-testid="recovery-copy-verdict"]')?.textContent,
      ).toContain("Could not copy");
      return true;
    }, 2000);
  });

  it("download produces a text/plain .txt Blob through a real anchor click", async () => {
    const created: Blob[] = [];
    const revoke = vi.fn();
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: vi.fn((blob: Blob) => {
        created.push(blob);
        return "blob:recovery-codes";
      }),
      revokeObjectURL: revoke,
    });
    const clicks: string[] = [];
    const originalClick = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function click(this: HTMLAnchorElement) {
      clicks.push(this.download);
      return;
    };
    try {
      const { container } = await mountWithCodes();
      await click(container, "recovery-download");
      expect(clicks).toEqual(["vesma-eyes-recovery-codes.txt"]);
      expect(created).toHaveLength(1);
      expect(created[0]?.type).toBe("text/plain");
      expect(revoke).toHaveBeenCalledWith("blob:recovery-codes");
      const text = await created[0]?.text();
      expect(text).toBe(TEN_CODES.join("\n") + "\n");
    } finally {
      HTMLAnchorElement.prototype.click = originalClick;
      vi.unstubAllGlobals();
    }
  });

  it("«I saved the codes» destroys the surface — the codes are gone from the state for good", async () => {
    const { container } = await mountWithCodes();
    await click(container, "recovery-done");
    expect(container.querySelector('[data-testid="recovery-codes-list"]')).toBeNull();
    expect(container.querySelector('[data-testid="recovery-codes"]')).toBeNull();
    // The status line is back (metadata only — there is no read-back path).
    expect(container.querySelector('[data-testid="recovery-status"]')?.textContent).toContain(
      "10 left",
    );
    expect(container.querySelector('[data-testid="recovery-generate"]')).toBeTruthy();
  });
});
