// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";

import { PasswordSignInForm } from "./PasswordAuthForms";
import type { SignInCredential } from "./PasswordAuthForms";
import { I18nProvider } from "@/i18n";
import { actUnmount } from "@/test/actTools";

/**
 * The sign-in form's credential leg switch (auth-recovery-codes card): the
 * «Пароль | Код восстановления» toggle renders ONE credential field at a
 * time, and the submit payload carries EXACTLY ONE credential —
 * `{username, password}` OR `{username, recovery_code}` (the server 422s
 * both/neither; the switch makes that shape unreachable by construction).
 * A leg flip drops the route's verdict and the submit-attempt state — a
 * stale verdict must not read as a verdict on the fresh form.
 */

const mountedRoots: Root[] = [];

function setInputValue(input: HTMLInputElement, value: string): void {
  const proto = Object.getPrototypeOf(input) as HTMLInputElement;
  Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function field(container: HTMLElement, testId: string): HTMLInputElement {
  const input = container.querySelector<HTMLInputElement>(`[data-testid="${testId}"]`);
  if (!input) throw new Error(`input "${testId}" not rendered`);
  return input;
}

async function mountForm(options: {
  onSubmit?: (username: string, credential: SignInCredential) => void;
  verdictText?: string;
  verdictFocus?: "username" | "password" | "code";
}): Promise<{
  container: HTMLElement;
  onSubmit: (username: string, credential: SignInCredential) => void;
  rerender: (verdictText: string | null, verdictFocus?: "username" | "password" | "code") => Promise<void>;
}> {
  const onSubmit: (username: string, credential: SignInCredential) => void =
    options.onSubmit ?? vi.fn((_username: string, _credential: SignInCredential) => undefined);
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  mountedRoots.push(root);
  const render = (verdictText: string | null, verdictFocus?: "username" | "password" | "code") =>
    act(async () => {
      root.render(
        <I18nProvider initialLang="en">
          <PasswordSignInForm
            pending={false}
            verdict={verdictText ? { text: verdictText, focus: verdictFocus } : null}
            onSubmit={onSubmit}
            onLegChange={() => undefined}
          />
        </I18nProvider>,
      );
    });
  await render(options.verdictText ?? null, options.verdictFocus);
  return {
    container,
    onSubmit,
    rerender: (verdictText, verdictFocus) => render(verdictText, verdictFocus),
  };
}

async function submit(container: HTMLElement): Promise<void> {
  const form = container.querySelector("form");
  if (!form) throw new Error("form not rendered");
  await act(async () => {
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
}

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(async () => {
  for (const root of mountedRoots.splice(0)) {
    await actUnmount(root);
  }
  document.body.innerHTML = "";
});

describe("PasswordSignInForm credential leg switch", () => {
  it("renders the password field by default; the recovery-code field is ABSENT (one credential at a time)", async () => {
    const { container } = await mountForm({});
    expect(field(container, "auth-password")).toBeTruthy();
    expect(container.querySelector('[data-testid="auth-recovery-code"]')).toBeNull();
    expect(container.querySelector('[data-testid="auth-credential-leg"]')?.textContent).toContain(
      "Password",
    );
    expect(container.querySelector('[data-testid="auth-credential-leg"]')?.textContent).toContain(
      "Recovery code",
    );
  });

  it("switching to the code leg removes the password field and shows the mono code field", async () => {
    const { container } = await mountForm({});
    const leg = container.querySelector('[data-testid="auth-credential-leg"]');
    const buttons = leg?.querySelectorAll("button");
    if (!buttons || buttons.length !== 2) throw new Error("leg switch buttons not rendered");
    await act(async () => {
      (buttons[1] as HTMLButtonElement).click();
    });
    expect(field(container, "auth-recovery-code")).toBeTruthy();
    expect(container.querySelector('[data-testid="auth-password"]')).toBeNull();
    // The look-alike contract: the code field carries the mono face.
    expect(field(container, "auth-recovery-code").className).toContain("font-mono");
  });

  it("password-leg submit carries {kind: password} and NO code — the wire never sees two credentials", async () => {
    const onSubmit = vi.fn();
    const { container } = await mountForm({ onSubmit });
    setInputValue(field(container, "auth-username"), "abyss");
    setInputValue(field(container, "auth-password"), "parol-nadezhnyy-123");
    await submit(container);
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith("abyss", {
      kind: "password",
      password: "parol-nadezhnyy-123",
    });
  });

  it("code-leg submit carries {kind: recovery-code} and NO password key — exactly one credential", async () => {
    const onSubmit = vi.fn();
    const { container } = await mountForm({ onSubmit });
    setInputValue(field(container, "auth-username"), "abyss");
    // Switch to the code leg (second segment button).
    const buttons = container
      .querySelector('[data-testid="auth-credential-leg"]')
      ?.querySelectorAll("button");
    await act(async () => {
      (buttons?.[1] as HTMLButtonElement).click();
    });
    setInputValue(field(container, "auth-recovery-code"), "Ab3D-9K2M-H4J6");
    await submit(container);
    expect(onSubmit).toHaveBeenCalledTimes(1);
    const credential = onSubmit.mock.calls[0]?.[1] as SignInCredential;
    expect(credential).toEqual({ kind: "recovery-code", code: "Ab3D-9K2M-H4J6" });
    expect("password" in credential).toBe(false);
  });

  it("an empty code field is refused locally (focus), never sent to the wire", async () => {
    const onSubmit = vi.fn();
    const { container } = await mountForm({ onSubmit });
    setInputValue(field(container, "auth-username"), "abyss");
    const buttons = container
      .querySelector('[data-testid="auth-credential-leg"]')
      ?.querySelectorAll("button");
    await act(async () => {
      (buttons?.[1] as HTMLButtonElement).click();
    });
    await submit(container);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(
      container.querySelector('[data-testid="auth-recovery-code-issue"]')?.textContent,
    ).toContain("Enter the recovery code.");
    expect(document.activeElement).toBe(field(container, "auth-recovery-code"));
  });

  it("a leg flip clears the submit-attempt state — no stale required-issue on the fresh field", async () => {
    const { container } = await mountForm({});
    // Attempt a submit with everything empty: both visible fields shout.
    await submit(container);
    expect(
      container.querySelector('[data-testid="auth-username-issue"]')?.textContent,
    ).toContain("Enter the name");
    // Flip to the code leg — the fresh field must NOT inherit the shout.
    const buttons = container
      .querySelector('[data-testid="auth-credential-leg"]')
      ?.querySelectorAll("button");
    await act(async () => {
      (buttons?.[1] as HTMLButtonElement).click();
    });
    expect(container.querySelector('[data-testid="auth-recovery-code-issue"]')).toBeNull();
  });

  it("a FRESH 401 verdict on the code leg moves the caret into the code field", async () => {
    // The real flow: the user is ON the code leg when the wire answers —
    // the verdict object is new, the hook focuses its field.
    const { container, rerender } = await mountForm({});
    const buttons = container
      .querySelector('[data-testid="auth-credential-leg"]')
      ?.querySelectorAll("button");
    await act(async () => {
      (buttons?.[1] as HTMLButtonElement).click();
    });
    await rerender("Wrong name or recovery code.", "code");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10));
    });
    expect(document.activeElement).toBe(field(container, "auth-recovery-code"));
  });
});
