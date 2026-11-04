import { useEffect, useMemo, useRef, useState } from "react";
import { useT, useI18n } from "@/i18n";
import { useToast } from "@/components/Toast/toastContext";
import { Button } from "@/components/ui/button";
import { useAuthOptional } from "@/features/auth/AuthContext";
import { useUiToken } from "@/features/ui-token/UiTokenContext";
import { PasswordAuthClient, PasswordRateLimitedError } from "@/gateway/passwordAuth";
import type { RecoveryCodesStatusResult } from "@/gateway/passwordAuth";
import { isApiError } from "@/lib/errors";
import { TextField, VerdictLine, useVerdictFocus } from "@/features/ui-token/PasswordAuthForms";
import type { FormVerdict } from "@/features/ui-token/PasswordAuthForms";
import { HubSection } from "./HubSection";

/**
 * «Коды восстановления» — the settings-hub block for one-time sign-in codes
 * (auth-recovery-codes card, `POST /api/auth/recovery-codes` +
 * `GET /api/auth/recovery-codes/status`). The FE mirrors the server's
 * security posture:
 *
 * - Generation ALWAYS requires the current password (the server verifies it
 *   against the target account's hash — the re-auth is non-negotiable), so
 *   the button opens an inline confirm step with a password field. The
 *   section supports BOTH admission legs like the password section above:
 *   the `vesmaro_auth` session (self; no name field) and the `vesmaro_ui`
 *   token (names the owner account — the name field renders ONLY there,
 *   the token carries no account identity).
 * - The codes ride ONE response and are never readable again (no read-back
 *   path server-side): the block shows them once — monospace, copy /
 *   download .txt / «Я сохранил коды» — with an explicit warning. Dismiss
 *   (or leaving the page) loses them forever, by design.
 * - Generation IS rotation: when a set is already active, the confirm step
 *   says the previous codes will stop working.
 *
 * Typeface note (owner requirement): the codes render in the app's mono
 * token (JetBrains Mono) — its lowercase `l` carries a tail and the server
 * alphabet drops `1`/`I`/`0`/`O` entirely, so a code cannot visually
 * collapse `l` into `1`.
 *
 * A11y: the auth-forms canon (labelled fields, reveal toggle, aria-live
 * verdict, focus to the offending field on 401 — wrong re-auth password);
 * the copy verdict is a polite live region (flash only on a RESOLVED write
 * — the EnrollmentDialog P2-2 rule); the download is a real .txt Blob.
 */

/** The section's three surfaces: status (+ confirm), then the one-shot codes. */
type Surface = "status" | "codes";
type StatusState = "idle" | "loading" | "ready" | "error";

function formatStamp(iso: string, lang: "ru" | "en"): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat(lang === "ru" ? "ru-RU" : "en-GB", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(date);
}

export function RecoveryCodesSection({ client }: { client?: PasswordAuthClient } = {}) {
  const t = useT();
  const { lang } = useI18n();
  const toast = useToast();
  const auth = useAuthOptional();
  const { tokenPresent } = useUiToken();
  const passwordUser = auth?.passwordUser ?? null;
  const sessionLeg = passwordUser !== null;
  const available = sessionLeg || tokenPresent;
  const wire = useMemo(() => client ?? new PasswordAuthClient(), [client]);

  const [surface, setSurface] = useState<Surface>("status");
  const [status, setStatus] = useState<RecoveryCodesStatusResult | null>(null);
  // The session leg's mount read starts NOW (the effect fires it) — the
  // first paint is already «Читаем статус…», not a lying idle.
  const [statusState, setStatusState] = useState<StatusState>(() =>
    passwordUser !== null ? "loading" : "idle",
  );
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [password, setPassword] = useState("");
  const [revealed, setRevealed] = useState(false);
  const [pending, setPending] = useState(false);
  const [verdict, setVerdict] = useState<FormVerdict | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  // The ui-token leg's target name (the session leg is always self).
  const [username, setUsername] = useState("");

  const passwordRef = useRef<HTMLInputElement>(null);
  useVerdictFocus(verdict, { password: passwordRef });

  // Stale-response guard: only the newest status read may paint.
  const seqRef = useRef(0);

  const hasSet = status !== null && status.generated_at !== "";

  /** Read the active-set status (event handlers only — the mount read is
   * the effect's own promise chain, no synchronous setState in the effect
   * body: the initial «loading» comes from the state initializer). The
   * session leg omits the name (self); the token leg requires it — until a
   * name is typed the line stays idle (an honest «введите имя», not a 422
   * from the wire). */
  const loadStatus = (name?: string) => {
    if (!available) return;
    const target = sessionLeg ? undefined : (name ?? username).trim();
    if (!sessionLeg && (target ?? "").length === 0) {
      seqRef.current += 1;
      setStatus(null);
      setStatusState("idle");
      return;
    }
    const seq = ++seqRef.current;
    setStatusState("loading");
    wire
      .recoveryCodesStatus(target)
      .then((next) => {
        if (seq !== seqRef.current) return;
        setStatus(next);
        setStatusState("ready");
      })
      .catch(() => {
        if (seq !== seqRef.current) return;
        setStatus(null);
        setStatusState("error");
      });
  };

  // Session leg: the account is known at mount — one read through the SAME
  // stale-guarded chain (all setState in promise callbacks; the token leg
  // waits for its username — the field's blur triggers the read).
  useEffect(() => {
    if (!sessionLeg) return;
    const seq = ++seqRef.current;
    let alive = true;
    wire
      .recoveryCodesStatus()
      .then((next) => {
        if (!alive || seq !== seqRef.current) return;
        setStatus(next);
        setStatusState("ready");
      })
      .catch(() => {
        if (!alive || seq !== seqRef.current) return;
        setStatus(null);
        setStatusState("error");
      });
    return () => {
      alive = false;
      seqRef.current += 1;
    };
  }, [sessionLeg, available, wire]);

  /** Human verdicts from the wire: 401 = wrong re-auth password (the caret
   * returns to the field), 403 = existence-neutral refusal, 429 = the
   * server's Retry-After, everything else one honest failure line with the
   * server's words on the expandable tech line. */
  const verdictFrom = (error: unknown): FormVerdict => {
    if (error instanceof PasswordRateLimitedError) {
      return {
        text: t("settings.security.tooManyAttempts", { n: error.retryAfterSeconds ?? 60 }),
      };
    }
    const status = isApiError(error) ? error.status : 0;
    const detail =
      isApiError(error) && !/^\d{3}\b/.test(error.message) && error.message.length < 200
        ? error.message
        : undefined;
    if (status === 401) {
      return { text: t("settings.recovery.wrongPassword"), focus: "password" };
    }
    if (status === 403) {
      return { text: t("settings.recovery.forbidden") };
    }
    return { text: t("settings.recovery.failed"), detail };
  };

  const openConfirm = () => {
    setVerdict(null);
    setPassword("");
    setRevealed(false);
    setConfirmOpen(true);
  };

  const closeConfirm = () => {
    setConfirmOpen(false);
    setVerdict(null);
    setPassword("");
    setRevealed(false);
  };

  const generate = () => {
    if (!available || pending || password.length === 0) return;
    setPending(true);
    setVerdict(null);
    wire
      .generateRecoveryCodes({
        password,
        ...(sessionLeg ? {} : { username: username.trim() }),
      })
      .then((result) => {
        // The ONE response that ever carries the codes — surface it at once.
        setCodes(result.codes);
        setSurface("codes");
        setConfirmOpen(false);
        setPassword("");
        setVerdict(null);
        toast.push({ kind: "ok", title: t("settings.recovery.generatedToast") });
        // The fresh set: remaining must read 10 — refresh the status line.
        loadStatus(sessionLeg ? undefined : username);
      })
      .catch((error: unknown) => {
        setVerdict(verdictFrom(error));
      })
      .finally(() => {
        setPending(false);
      });
  };

  const finishCodes = () => {
    // The codes leave the screen (and the state) for good — there is no
    // read-back path; the status line below carries the metadata only.
    setCodes(null);
    setSurface("status");
  };

  const copyCodes = () => {
    if (!codes) return;
    const text = codes.join("\n");
    // Optional chaining keeps a clipboard-less harness honest: the verdict
    // says the write did NOT happen, never flashes success.
    const clipboard = navigator.clipboard;
    if (!clipboard) {
      setCopyState("failed");
      return;
    }
    void clipboard.writeText(text).then(
      () => setCopyState("copied"),
      () => setCopyState("failed"),
    );
  };

  const downloadCodes = () => {
    if (!codes) return;
    const blob = new Blob([codes.join("\n") + "\n"], { type: "text/plain" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "vesma-eyes-recovery-codes.txt";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  };

  return (
    <HubSection id="recovery-codes" title={t("settings.recovery.title")}>
      <p data-testid="recovery-leg-line" className="text-xs text-foreground-secondary">
        {available
          ? sessionLeg
            ? t("settings.recovery.honestySession")
            : t("settings.recovery.honestyToken")
          : t("settings.recovery.unavailable")}
      </p>

      {available && surface === "status" ? (
        <>
          {/* The ui-token leg names its target (the token carries no
           * account identity) — the field renders ONLY on that leg. */}
          {!sessionLeg ? (
            <div className="max-w-md">
              <TextField
                id="recovery-username"
                testId="recovery-username"
                label={t("settings.security.usernameLabel")}
                value={username}
                onChange={setUsername}
                onBlur={() => loadStatus()}
                autoComplete="username"
                issue={null}
                issueText=""
                disabled={pending || confirmOpen}
                spellCheck
              />
            </div>
          ) : null}

          <div data-testid="recovery-status" aria-live="polite" className="text-xs">
            {statusState === "loading" ? (
              <span className="text-foreground-secondary">{t("settings.recovery.statusLoading")}</span>
            ) : statusState === "error" ? (
              <span className="text-warning">{t("settings.recovery.statusError")}</span>
            ) : statusState === "idle" ? (
              <span className="text-foreground-muted">{t("settings.security.usernameLabel")}: —</span>
            ) : hasSet ? (
              <span className="text-foreground-secondary">
                {t("settings.recovery.statusSet", {
                  date: formatStamp(status!.generated_at, lang),
                  remaining: status!.remaining,
                })}
              </span>
            ) : (
              <span className="text-foreground-secondary">{t("settings.recovery.statusNone")}</span>
            )}
          </div>

          {confirmOpen ? (
            <div
              data-testid="recovery-confirm"
              className="max-w-md space-y-3 rounded-md border border-border-subtle bg-elevated p-3"
            >
              <VerdictLine verdict={verdict} />
              <h3 className="text-sm font-medium text-foreground">
                {t("settings.recovery.confirmTitle")}
              </h3>
              <p className="text-xs text-foreground-secondary">
                {t("settings.recovery.confirmLead")}{" "}
                {hasSet ? t("settings.recovery.rotationNote") : null}
              </p>
              <TextField
                id="recovery-password"
                testId="recovery-password"
                label={t("settings.security.currentLabel")}
                type="password"
                value={password}
                onChange={setPassword}
                onBlur={() => undefined}
                autoComplete="current-password"
                issue={null}
                issueText=""
                disabled={pending}
                inputRef={passwordRef}
                revealable
                revealed={revealed}
                onToggleReveal={() => setRevealed((current) => !current)}
                autoFocus
              />
              <div className="flex justify-end gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  data-testid="recovery-cancel"
                  onClick={closeConfirm}
                  disabled={pending}
                >
                  {t("settings.recovery.cancel")}
                </Button>
                <Button
                  type="button"
                  data-testid="recovery-confirm-submit"
                  onClick={generate}
                  disabled={pending || password.length === 0}
                  loading={pending}
                >
                  {t("settings.recovery.confirmGenerate")}
                </Button>
              </div>
            </div>
          ) : (
            <div>
              <Button
                type="button"
                size="sm"
                data-testid="recovery-generate"
                onClick={openConfirm}
              >
                {hasSet ? t("settings.recovery.regenerate") : t("settings.recovery.generate")}
              </Button>
            </div>
          )}
        </>
      ) : null}

      {available && surface === "codes" && codes !== null ? (
        <div
          data-testid="recovery-codes"
          className="max-w-md space-y-2 rounded-md border border-warning/40 bg-elevated p-3"
        >
          <h3 className="text-sm font-medium text-foreground">
            {t("settings.recovery.codesTitle", { count: codes.length })}
          </h3>
          {/* The warning is the FIRST thing read (the one-shot contract):
           * warning colour AND text — never colour alone (WCAG 1.4.1). */}
          <p data-testid="recovery-codes-warning" className="text-xs font-medium text-warning">
            {t("settings.recovery.codesWarning")}
          </p>
          {/* The mono face is the look-alike contract: JetBrains Mono's
           * tailed `l`; the server alphabet has no `1` at all. */}
          <div
            data-testid="recovery-codes-list"
            className="grid grid-cols-1 gap-x-6 gap-y-0.5 rounded-sm bg-well p-2 font-mono text-sm leading-relaxed text-foreground sm:grid-cols-2"
          >
            {codes.map((code) => (
              <code key={code} className="whitespace-nowrap">
                {code}
              </code>
            ))}
          </div>
          <div aria-live="polite" data-testid="recovery-copy-verdict" className="text-xs">
            {copyState === "copied" ? (
              <span className="text-foreground-secondary">{t("settings.recovery.copied")}</span>
            ) : copyState === "failed" ? (
              <span className="text-warning">{t("settings.recovery.copyFailed")}</span>
            ) : null}
          </div>
          <div className="flex flex-wrap justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid="recovery-copy"
              onClick={copyCodes}
            >
              {t("settings.recovery.copy")}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid="recovery-download"
              onClick={downloadCodes}
            >
              {t("settings.recovery.download")}
            </Button>
            <Button type="button" size="sm" data-testid="recovery-done" onClick={finishCodes}>
              {t("settings.recovery.done")}
            </Button>
          </div>
        </div>
      ) : null}
    </HubSection>
  );
}
