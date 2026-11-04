import { useEffect, useId, useRef, useState } from "react";
import { Eye, EyeOff } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useT } from "@/i18n";
import { SegmentedControl } from "@/features/settings/SegmentedControl";
import { validateRegister, isValid } from "./passwordValidation";
import type { FieldIssue } from "./passwordValidation";

/**
 * The password forms of the /auth route (ME-080, 07k §4.1; fix/recovery-ux
 * adds the third): «Вход» (username + password), «Регистрация» (username +
 * password + confirm) and the recovery step 2 «Задать новый пароль»
 * (username + password + confirm, NO current — the token leg of
 * `POST /auth/password`). Pure surfaces — the submit goes to the
 * AuthProvider's wire methods and the ROUTE owns the outcomes (redirect,
 * toast); a server refusal comes back as a structured `verdict` and
 * renders inline, never as a toast, never a reload.
 *
 * A11y (07k §4.1/§4.4): every field is labelled; the password masks behind
 * type=password with an explicit eye toggle (aria-pressed, ≥24px target);
 * client validation speaks after the first blur (a field the user has not
 * left yet never shouts); issues ride aria-invalid + aria-describedby; the
 * verdict region is an aria-live="polite" line with the «Ошибка:» prefix —
 * not colour alone (WCAG 3.3.1/1.4.1); failed submits move focus to the
 * offending field.
 *
 * Client validation mirrors the server contract exactly (passwordValidation
 * is its pure core): the wire stays the authority, 422s (bounds/charset that
 * slipped past) render the server's human detail.
 */

/** Shared input look — the UiTokenLoginForm field, minus the mono face
 * (names and passwords are human words, not pasted machine values).
 * Exported for the settings security form (ME-080 follow-up) — ONE field canon. */
export const inputClass =
  "h-12 md:h-9 w-full rounded-md border border-border bg-well px-2 pr-9 text-sm text-foreground placeholder:text-foreground-muted focus-visible:border-iris-bright focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus disabled:opacity-60";

/** Inline verdict the route hands back after a failed submit. `focus` also
 * carries "current" — the settings security form's 401 beat (wrong current
 * password) focuses THAT field; the auth forms never emit it. "code" is the
 * recovery-code leg's 401 beat (auth-recovery-codes card): the code field
 * takes the caret, the name field keeps its value. */
export interface FormVerdict {
  /** The main human line (already localized). */
  text: string;
  /** Optional secondary line (server detail). */
  detail?: string;
  /** Which field receives focus when the verdict lands. */
  focus?: "username" | "current" | "password" | "confirm" | "code";
}

/** The sign-in credential — EXACTLY ONE per submit (auth-recovery-codes
 * card; the server 422s both/neither). The leg switch on the form
 * guarantees the shape by construction: one credential field at a time. */
export type SignInCredential =
  | { kind: "password"; password: string }
  | { kind: "recovery-code"; code: string };

/** Shared one-row text field with blur-gated issue display. Exported for the
 * settings security form (ME-080 follow-up) — the same a11y canon: labelled,
 * aria-invalid + describedby, optional reveal toggle, optional static hint. */
export function TextField({
  id,
  testId,
  label,
  type = "text",
  value,
  onChange,
  onBlur,
  autoComplete,
  issue,
  issueText,
  disabled,
  inputRef,
  spellCheck = false,
  revealable = false,
  revealed,
  onToggleReveal,
  hint,
  placeholder,
  autoFocus = false,
  mono = false,
}: {
  id: string;
  /** Stable hook for tests — the label/id stays the useId-generated pair
   * (two forms mount at once; the ME-043 duplicate-id lesson). */
  testId: string;
  label: string;
  type?: "text" | "password";
  value: string;
  onChange: (value: string) => void;
  onBlur: () => void;
  autoComplete: string;
  issue: FieldIssue;
  issueText: string;
  disabled: boolean;
  inputRef?: React.RefObject<HTMLInputElement>;
  spellCheck?: boolean;
  revealable?: boolean;
  revealed?: boolean;
  onToggleReveal?: () => void;
  /** Optional static hint line under the field (e.g. «если входили по
   * паролю») — supplementary, never replaces the issue line. */
  hint?: string;
  /** Optional in-field example (fix/recovery-ux: «например, abyss» on the
   * recovery form's empty name field — the user recovers an account whose
   * name they know but the form must not presume). */
  placeholder?: string;
  /** Take the caret on mount — only for a surface that just BECAME the
   * live step (the recovery set-password form after the token step; the
   * 07k §4.4 panel-switch beat). Never on a page's initial paint. */
  autoFocus?: boolean;
  /** Mono face (auth-recovery-codes): the field carries a pasted machine
   * value — the recovery code over a look-alike-free alphabet that still
   * contains `l`, so the face must keep `l` apart from `1` (JetBrains Mono:
   * the tailed `l`, and `1` is not in the server alphabet at all). */
  mono?: boolean;
}) {
  const t = useT();
  const issueId = `${id}-issue`;
  const invalid = issue !== null;
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="text-xs text-foreground-secondary">
        {label}
      </label>
      <div className="relative flex items-center">
        <input
          ref={inputRef}
          id={id}
          data-testid={testId}
          type={revealable && revealed ? "text" : type}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onBlur={onBlur}
          autoComplete={autoComplete}
          spellCheck={spellCheck}
          disabled={disabled}
          placeholder={placeholder}
          autoFocus={autoFocus || undefined}
          aria-invalid={invalid || undefined}
          aria-describedby={invalid ? issueId : undefined}
          className={mono ? `${inputClass} font-mono` : inputClass}
        />
        {revealable ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            disabled={disabled}
            onClick={onToggleReveal}
            aria-label={t(revealed ? "auth.route.hidePassword" : "auth.route.showPassword")}
            aria-pressed={revealed ?? false}
            className="absolute right-0.5 h-6 w-6"
          >
            {revealed ? (
              <EyeOff className="size-4" aria-hidden="true" />
            ) : (
              <Eye className="size-4" aria-hidden="true" />
            )}
          </Button>
        ) : null}
      </div>
      {invalid ? (
        <p id={issueId} data-testid={`${testId}-issue`} className="text-xs text-error">
          {issueText}
        </p>
      ) : null}
      {!invalid && hint ? (
        <p data-testid={`${testId}-hint`} className="text-xs text-foreground-muted">
          {hint}
        </p>
      ) : null}
    </div>
  );
}

/** The always-present polite live region for the submit verdict. Exported
 * for the settings security form (ME-080 follow-up) — same contract: 07k
 * §4.2 the line is announced without stealing focus; «Ошибка:» prefix — the
 * verdict is never colour alone; the server's own detail rides as an
 * EXPANDABLE tech line (fix/kora-auth-honesty): collapsed by default —
 * humans read the localized verdict; the raw server words stay one click
 * away for diagnostics, with the full text on the summary's title tooltip. */
export function VerdictLine({ verdict }: { verdict: FormVerdict | null }) {
  const t = useT();
  return (
    <div aria-live="polite" data-testid="auth-verdict">
      {verdict ? (
        <>
          <p className="text-xs text-error">
            <span className="font-medium">{t("auth.route.verdictPrefix")}</span>{" "}
            {verdict.text}
          </p>
          {verdict.detail ? (
            <details
              data-testid="auth-verdict-detail"
              className="mt-0.5 text-xs text-foreground-secondary"
            >
              <summary
                title={verdict.detail}
                className="cursor-pointer select-none rounded-sm underline-offset-2 hover:text-foreground hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus"
              >
                {t("auth.route.techDetail")}
              </summary>
              <p className="mt-1 break-words font-mono">{verdict.detail}</p>
            </details>
          ) : null}
        </>
      ) : null}
    </div>
  );
}

/** Focus the first offending field after a failed submit (07k §4.2).
 * Exported for the settings security form (ME-080 follow-up). */
export function focusField(
  focus: FormVerdict["focus"],
  refs: Partial<
    Record<
      "username" | "current" | "password" | "confirm" | "code",
      React.RefObject<HTMLInputElement>
    >
  >,
): void {
  if (!focus) return;
  refs[focus]?.current?.focus();
}

/** Move focus to the offending field whenever a NEW verdict lands — an
 * effect (post-commit) so the verdict line exists before focus moves, and
 * the polite live region announces while the caret sits in the field.
 * Exported for the settings security form (ME-080 follow-up). */
export function useVerdictFocus(
  verdict: FormVerdict | null,
  refs: Partial<
    Record<
      "username" | "current" | "password" | "confirm" | "code",
      React.RefObject<HTMLInputElement>
    >
  >,
): void {
  const last = useRef<FormVerdict | null>(null);
  useEffect(() => {
    if (verdict && verdict !== last.current) focusField(verdict.focus, refs);
    last.current = verdict;
    // refs are stable per mount; the verdict object is the trigger.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [verdict]);
}

/**
 * «Вход» — username + ONE credential (auth-recovery-codes card): the leg
 * switch «Пароль | Код восстановления» picks the credential field, and the
 * submit payload carries exactly one credential — `{username, password}` OR
 * `{username, recovery_code}` (the server 422s both/neither; the switch
 * makes that shape unreachable by construction — never two fields at once).
 * Empty-only client check (an unknown name must reach the SAME neutral 401
 * as a wrong credential, never a local verdict); everything else is the
 * server's word. Switching legs drops the route's verdict — it describes
 * the abandoned attempt's credential, not the fresh form.
 */
export function PasswordSignInForm({
  pending,
  verdict,
  onSubmit,
  onLegChange,
}: {
  pending: boolean;
  verdict: FormVerdict | null;
  onSubmit: (username: string, credential: SignInCredential) => void;
  /** The route learns the leg (the card's lead line follows it) and clears
   * its verdict (a stale verdict would describe the other leg's attempt). */
  onLegChange?: (leg: "password" | "recovery-code") => void;
}) {
  const t = useT();
  const usernameId = useId();
  const passwordId = useId();
  const codeId = useId();
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const codeRef = useRef<HTMLInputElement>(null);
  const [leg, setLeg] = useState<"password" | "recovery-code">("password");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [revealed, setRevealed] = useState(false);
  const [usernameTouched, setUsernameTouched] = useState(false);
  const [passwordTouched, setPasswordTouched] = useState(false);
  const [codeTouched, setCodeTouched] = useState(false);
  const [submitAttempted, setSubmitAttempted] = useState(false);

  // Sign-in polices only "not empty" (07k §4.1 shape rules are for
  // registration): an unknown name must reach the SAME neutral 401 as a
  // wrong credential, never a local verdict that reveals what exists. A
  // malformed code is NOT refused locally either — the server answers the
  // neutral 401 for a wrong-shaped guess by contract.
  const usernameIssueNow =
    (submitAttempted || usernameTouched) && username.trim().length === 0 ? "required" : null;
  const passwordIssueNow =
    leg === "password" && (submitAttempted || passwordTouched) && password.length === 0
      ? "required"
      : null;
  const codeIssueNow =
    leg === "recovery-code" && (submitAttempted || codeTouched) && code.trim().length === 0
      ? "required"
      : null;

  // A fresh verdict moves focus to the offending field (07k §4.2).
  useVerdictFocus(verdict, { username: usernameRef, password: passwordRef, code: codeRef });

  const switchLeg = (next: "password" | "recovery-code") => {
    if (next === leg || pending) return;
    setLeg(next);
    setSubmitAttempted(false);
    onLegChange?.(next);
  };

  const submit = () => {
    setSubmitAttempted(true);
    const trimmed = username.trim();
    if (leg === "password") {
      if (trimmed.length === 0 || password.length === 0 || pending) {
        if (trimmed.length === 0) usernameRef.current?.focus();
        else if (password.length === 0) passwordRef.current?.focus();
        return;
      }
      onSubmit(trimmed, { kind: "password", password });
    } else {
      if (trimmed.length === 0 || code.trim().length === 0 || pending) {
        if (trimmed.length === 0) usernameRef.current?.focus();
        else if (code.trim().length === 0) codeRef.current?.focus();
        return;
      }
      onSubmit(trimmed, { kind: "recovery-code", code: code.trim() });
    }
  };

  return (
    <>
      <VerdictLine verdict={verdict} />
      <form
        className="mt-3 space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <TextField
          id={usernameId}
          testId="auth-username"
          label={t("auth.route.usernameLabel")}
          value={username}
          onChange={setUsername}
          onBlur={() => setUsernameTouched(true)}
          autoComplete="username"
          issue={usernameIssueNow}
          issueText={t("auth.route.errRequiredUsername")}
          disabled={pending}
          inputRef={usernameRef}
        />
        {/* The credential leg switch (auth-recovery-codes): the settings
         * SegmentedControl grammar (role=group + aria-pressed, state never
         * colour-only) — the ONE credential choice, not a navigation. */}
        <div data-testid="auth-credential-leg">
          <SegmentedControl<"password" | "recovery-code">
            label={t("auth.route.legLabel")}
            labelId="auth-leg-label"
            value={leg}
            options={[
              { value: "password", label: t("auth.route.legPassword") },
              { value: "recovery-code", label: t("auth.route.legRecoveryCode") },
            ]}
            onChange={switchLeg}
          />
        </div>
        {leg === "password" ? (
          <TextField
            id={passwordId}
            testId="auth-password"
            label={t("auth.route.passwordLabel")}
            type="password"
            value={password}
            onChange={setPassword}
            onBlur={() => setPasswordTouched(true)}
            autoComplete="current-password"
            issue={passwordIssueNow}
            issueText={t("auth.route.errRequiredPassword")}
            disabled={pending}
            inputRef={passwordRef}
            revealable
            revealed={revealed}
            onToggleReveal={() => setRevealed((current) => !current)}
          />
        ) : (
          <TextField
            id={codeId}
            testId="auth-recovery-code"
            label={t("auth.route.recoveryCodeLabel")}
            type="text"
            value={code}
            onChange={setCode}
            onBlur={() => setCodeTouched(true)}
            autoComplete="one-time-code"
            issue={codeIssueNow}
            issueText={t("auth.route.errRequiredRecoveryCode")}
            disabled={pending}
            inputRef={codeRef}
            spellCheck={false}
            placeholder="xxxx-xxxx-xxxx"
            hint={t("auth.route.recoveryCodeHint")}
            mono
          />
        )}
        <div className="flex justify-end">
          <Button type="submit" size="sm" disabled={pending}>
            {pending ? t("auth.route.signingIn") : t("login.submit")}
          </Button>
        </div>
      </form>
    </>
  );
}

/**
 * «Регистрация» — username + password + confirm, with the one product line
 * under the heading (07k §4.1: «Первый созданный аккаунт становится
 * владельцем борта»). Client validation mirrors the server contract
 * (live after the first blur); the confirm mismatch gets its own field
 * verdict, server 4xx refits come back as the route's verdict.
 */
export function PasswordRegisterForm({
  pending,
  verdict,
  note,
  onSubmit,
}: {
  pending: boolean;
  verdict: FormVerdict | null;
  /** The owner-policy product line (07k §4.1). */
  note: string;
  onSubmit: (username: string, password: string) => void;
}) {
  const t = useT();
  const usernameId = useId();
  const passwordId = useId();
  const confirmId = useId();
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [revealed, setRevealed] = useState(false);
  const [touched, setTouched] = useState({ username: false, password: false, confirm: false });
  const [submitAttempted, setSubmitAttempted] = useState(false);

  const validation = validateRegister(username, password, confirm);
  const live = submitAttempted || touched.username || touched.password || touched.confirm;
  const shown: typeof validation = live
    ? validation
    : { username: null, password: null, confirm: null };

  const issueText = (field: "username" | "password" | "confirm"): string => {
    switch (validation[field]) {
      case "required":
        return t(
          field === "username"
            ? "auth.route.errRequiredUsername"
            : field === "password"
              ? "auth.route.errRequiredPassword"
              : "auth.route.errRequiredConfirm",
        );
      case "username":
        return t("auth.route.errUsername");
      case "password":
        return t("auth.route.errPassword");
      case "confirm":
        return t("auth.route.errConfirm");
      default:
        return "";
    }
  };

  // Verdict-focus, same pattern as the sign-in form.
  useVerdictFocus(verdict, {
    username: usernameRef,
    password: passwordRef,
    confirm: confirmRef,
  });

  const submit = () => {
    setSubmitAttempted(true);
    if (!isValid(validation) || pending) {
      // Focus the first offending field right away (client-side refusal).
      const first: FormVerdict["focus"] =
        validation.username !== null
          ? "username"
          : validation.password !== null
            ? "password"
            : validation.confirm !== null
              ? "confirm"
              : undefined;
      focusField(first, { username: usernameRef, password: passwordRef, confirm: confirmRef });
      return;
    }
    onSubmit(username.trim(), password);
  };

  return (
    <>
      <p
        data-testid="auth-route-signup-note"
        className="rounded-md bg-elevated p-2 text-xs text-foreground-secondary"
      >
        {note}
      </p>
      <VerdictLine verdict={verdict} />
      <form
        className="mt-3 space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <TextField
          id={usernameId}
          testId="auth-reg-username"
          label={t("auth.route.usernameLabel")}
          value={username}
          onChange={setUsername}
          onBlur={() => setTouched((current) => ({ ...current, username: true }))}
          autoComplete="username"
          issue={shown.username}
          issueText={issueText("username")}
          disabled={pending}
          inputRef={usernameRef}
        />
        <TextField
          id={passwordId}
          testId="auth-reg-password"
          label={t("auth.route.passwordLabel")}
          type="password"
          value={password}
          onChange={setPassword}
          onBlur={() => setTouched((current) => ({ ...current, password: true }))}
          autoComplete="new-password"
          issue={shown.password}
          issueText={issueText("password")}
          disabled={pending}
          inputRef={passwordRef}
          revealable
          revealed={revealed}
          onToggleReveal={() => setRevealed((current) => !current)}
        />
        <TextField
          id={confirmId}
          testId="auth-reg-confirm"
          label={t("auth.route.confirmLabel")}
          type="password"
          value={confirm}
          onChange={setConfirm}
          onBlur={() => setTouched((current) => ({ ...current, confirm: true }))}
          autoComplete="new-password"
          issue={shown.confirm}
          issueText={issueText("confirm")}
          disabled={pending}
          inputRef={confirmRef}
        />
        <p className="text-xs text-foreground-muted">
          {t("auth.route.passwordHint")} {t("auth.route.usernameHint")}
        </p>
        <div className="flex justify-end">
          <Button type="submit" size="sm" disabled={pending}>
            {pending ? t("auth.route.creating") : t("auth.route.registerSubmit")}
          </Button>
        </div>
      </form>
    </>
  );
}

/**
 * Recovery step 2 (fix/recovery-ux): «Задать новый пароль» after a
 * successful token sign-in on the /auth route. The `vesmaro_ui` token leg
 * of `POST /auth/password` — NO current-password field, by contract and by
 * product: the whole point of recovery is that the forgotten password is
 * never asked for (the owner's prod-1.64.0 complaint — the settings form's
 * always-rendered «Текущий пароль» field read as «the old one is required»
 * and the form was abandoned).
 *
 * The name field starts EMPTY (the account to recover is typed, never
 * presumed — the prefill would look like we know something the user
 * hasn't said) with the human example in the placeholder. Client
 * validation mirrors the server contract (validateRegister — the same
 * shape rules as registration); a 403 (non-owner OR unknown account — the
 * same answer, no oracle) comes back as the route's verdict.
 *
 * A11y: the same form canon verbatim (labelled fields, aria-invalid +
 * describedby, reveal toggle, aria-live verdict, focus to the offending
 * field); zero motion — reduced-motion safe by construction.
 */
export function PasswordRecoveryForm({
  pending,
  verdict,
  onSubmit,
}: {
  pending: boolean;
  verdict: FormVerdict | null;
  onSubmit: (username: string, password: string) => void;
}) {
  const t = useT();
  const usernameId = useId();
  const passwordId = useId();
  const confirmId = useId();
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [revealed, setRevealed] = useState(false);
  const [touched, setTouched] = useState({ username: false, password: false, confirm: false });
  const [submitAttempted, setSubmitAttempted] = useState(false);

  const validation = validateRegister(username, password, confirm);
  const live = submitAttempted || touched.username || touched.password || touched.confirm;
  const shown: typeof validation = live
    ? validation
    : { username: null, password: null, confirm: null };

  const issueText = (field: "username" | "password" | "confirm"): string => {
    switch (validation[field]) {
      case "required":
        return t(
          field === "username"
            ? "auth.route.errRequiredUsername"
            : field === "password"
              ? "auth.route.errRequiredPassword"
              : "auth.route.errRequiredConfirm",
        );
      case "username":
        return t("auth.route.errUsername");
      case "password":
        return t("auth.route.errPassword");
      case "confirm":
        return t("auth.route.errConfirm");
      default:
        return "";
    }
  };

  // Verdict-focus, same pattern as the sign-in form.
  useVerdictFocus(verdict, {
    username: usernameRef,
    password: passwordRef,
    confirm: confirmRef,
  });

  const submit = () => {
    setSubmitAttempted(true);
    if (!isValid(validation) || pending) {
      // Focus the first offending field right away (client-side refusal).
      const first: FormVerdict["focus"] =
        validation.username !== null
          ? "username"
          : validation.password !== null
            ? "password"
            : validation.confirm !== null
              ? "confirm"
              : undefined;
      focusField(first, { username: usernameRef, password: passwordRef, confirm: confirmRef });
      return;
    }
    onSubmit(username.trim(), password);
  };

  return (
    <>
      <VerdictLine verdict={verdict} />
      <form
        className="mt-3 space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <TextField
          id={usernameId}
          testId="auth-recovery-username"
          label={t("auth.route.recoveryUsernameLabel")}
          value={username}
          onChange={setUsername}
          onBlur={() => setTouched((current) => ({ ...current, username: true }))}
          autoComplete="username"
          issue={shown.username}
          issueText={issueText("username")}
          disabled={pending}
          inputRef={usernameRef}
          // The step just became the live surface — the caret starts where
          // the user continues (07k §4.4, same beat as the tab panels).
          placeholder={t("auth.route.recoveryUsernamePlaceholder")}
          spellCheck={false}
          autoFocus
        />
        <TextField
          id={passwordId}
          testId="auth-recovery-password"
          label={t("settings.security.newLabel")}
          type="password"
          value={password}
          onChange={setPassword}
          onBlur={() => setTouched((current) => ({ ...current, password: true }))}
          autoComplete="new-password"
          issue={shown.password}
          issueText={issueText("password")}
          disabled={pending}
          inputRef={passwordRef}
          revealable
          revealed={revealed}
          onToggleReveal={() => setRevealed((current) => !current)}
        />
        <TextField
          id={confirmId}
          testId="auth-recovery-confirm"
          label={t("settings.security.confirmLabel")}
          type="password"
          value={confirm}
          onChange={setConfirm}
          onBlur={() => setTouched((current) => ({ ...current, confirm: true }))}
          autoComplete="new-password"
          issue={shown.confirm}
          issueText={issueText("confirm")}
          disabled={pending}
          inputRef={confirmRef}
        />
        <p className="text-xs text-foreground-muted">
          {t("auth.route.passwordHint")} {t("auth.route.usernameHint")}
        </p>
        <div className="flex justify-end">
          <Button type="submit" size="sm" disabled={pending}>
            {pending ? t("auth.route.recoverySaving") : t("auth.route.recoverySubmit")}
          </Button>
        </div>
      </form>
    </>
  );
}
