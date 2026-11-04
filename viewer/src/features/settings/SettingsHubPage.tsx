import { useEffect, useState } from "react";
import { Link, useLocation } from "react-router";
import { Button } from "@/components/ui/button";
import { useTheme, THEME_PRESETS } from "@/components/theme-provider";
import { useDensity, DENSITIES } from "@/components/density-provider";
import { LANGUAGES, useI18n, useT } from "@/i18n";
import { setSidebarCollapsed, useSidebarCollapsedEffective } from "@/lib/sidebarState";
import { setBoardStyle, useBoardStyle } from "@/lib/boardStyleStore";
import { setMotion, useMotion, MOTIONS, type Motion } from "@/lib/motionStore";
import { setLiveLayer, useLiveLayer, type LiveLayer } from "@/lib/liveLayerStore";
import { ExecutionSettingsSection } from "@/features/agents/ExecutionSettingsPage";
import { AutomationSettingsSection } from "./AutomationSettingsSection";
import { SecuritySettingsSection } from "./SecuritySettingsSection";
import { RecoveryCodesSection } from "./RecoveryCodesSection";
import { NotCustomizable } from "./NotCustomizable";
import { SegmentedControl } from "./SegmentedControl";
import { HubSection } from "./HubSection";
import { SettingsMirror } from "./SettingsMirror";
import { pageGridClass } from "@/layout/pageGrid";

/**
 * `/system/settings` — the settings hub v2 (UI-23, spec 2026-09-23): ONE h1
 * + sibling sections in the owner's order (Внешний вид / Поведение / Доска /
 * Навигация / Исполнение / Автоматизация / Устройства / Безопасность) under
 * a sticky anchor menu. Principle «одно состояние, два управления» (§0/§4.3):
 * every local control here calls the SAME provider/store the context
 * controls call — theme/density/lang via the app providers, board style and
 * the sidebar via lib stores, motion via lib/motionStore. «Исполнение» and
 * «Автоматизация» are the server sections reused verbatim from v1 (UI-21).
 * «Безопасность» (ME-080 follow-up) is the password form — the LAST section:
 * an account action, not a preference. Each local section ends with a native
 * `<details>` of reasoned verdicts (§3.4) — the surfaces that deliberately
 * have no setting. Live preview IS the hub (§3.3): theme/density/lang apply
 * immediately through the providers; the board style carries the honest
 * deferred hint.
 */

/** Anchor map of the local sections (deep-linkable, spec §3.1). */
const HUB_SECTIONS = [
  { id: "appearance", titleKey: "settings.hub.appearanceTitle" },
  { id: "behavior", titleKey: "settings.hub.behaviorTitle" },
  { id: "board", titleKey: "settings.hub.boardTitle" },
  { id: "navigation", titleKey: "settings.hub.navigationTitle" },
  { id: "execution", titleKey: "settings.hub.executionTitle" },
  { id: "automation", titleKey: "settings.hub.automationTitle" },
  { id: "devices", titleKey: "settings.hub.devicesTitle" },
  { id: "security", titleKey: "settings.hub.securityTitle" },
] as const;

/** Owner: features/agents/executionPrefs.ts (the key stays private there). */
const ONBOARDING_DONE_KEY = "vesmaro.agents.onboardingDone";

/** Reset the AGW-4 hint so it auto-expands again on the Execution page. */
function resetOnboardingHint(): void {
  try {
    localStorage.setItem(ONBOARDING_DONE_KEY, "0");
  } catch {
    // Non-fatal: storage unavailable — the flag just stays as it was.
  }
}

export function SettingsHubPage() {
  const t = useT();
  const location = useLocation();

  // Anchor deep-links: react-router sets the hash before the async sections
  // mount — scroll once the target exists (v1 behaviour kept).
  useEffect(() => {
    if (!location.hash) return;
    document.getElementById(location.hash.slice(1))?.scrollIntoView();
  }, [location.hash]);

  return (
    <div className={pageGridClass("operational", "space-y-4")}>
      <h1 id="settings-title" className="text-xl font-semibold">
        {t("nav.systemSettings")}
      </h1>

      {/* Sticky anchor menu: sits BELOW the sticky breadcrumb bar (top-14 +
       * its 40px) so the two never overlap; horizontal scroll on narrow
       * screens; plain links — no JS active-section tracking (spec self-review). */}
      <nav
        aria-label={t("settings.hub.navLabel")}
        className="sticky top-24 z-10 overflow-x-auto rounded-md border border-border-subtle bg-background backdrop-blur-sm"
      >
        <ul className="flex w-max gap-1 p-1">
          {HUB_SECTIONS.map((section) => (
            <li key={section.id}>
              <a
                href={`#${section.id}`}
                className="block max-md:min-h-12 max-md:inline-flex max-md:items-center whitespace-nowrap rounded px-2.5 py-1.5 text-sm text-foreground-secondary transition-colors duration-instant hover:bg-elevated hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-iris-bright"
              >
                {t(section.titleKey)}
              </a>
            </li>
          ))}
        </ul>
      </nav>

      {/* U6 composition (≥1280): the sections column + the «Зеркало» rail —
       * a live DATA preview of the current look (380–480px, the v12 canon
       * measure), sticky beside the sections. NO living layer on Система
       * (the spec verdict; the honesty gate pins this page's frames). */}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1fr)_clamp(380px,30vw,480px)] xl:items-start">
        <div className="min-w-0 space-y-4">
          <AppearanceSection />
          <BehaviorSection />
          <BoardSection />
          <NavigationSection />
          {/* Server sections (v1, reused verbatim): the anchor + scroll margin
           * live on the wrapper so the reused blocks stay untouched. */}
          <div id="execution" className="scroll-mt-36">
            <ExecutionSettingsSection />
          </div>
          <div id="automation" className="scroll-mt-36">
            <AutomationSettingsSection />
          </div>
          <DevicesLinkSection />
          {/* ME-080 follow-up: the password section — LAST (an account action,
           * not a preference); the well + anchor live on the section itself. */}
          <SecuritySettingsSection />
          {/* auth-recovery-codes (cycle 5): one-time sign-in codes — after the
           * password section, same account-action block. */}
          <RecoveryCodesSection />
        </div>
        <aside
          aria-label={t("settings.mirror.title")}
          className="hidden xl:sticky xl:top-24 xl:block"
        >
          <SettingsMirror className="max-w-[480px]" />
        </aside>
      </div>
    </div>
  );
}

/** «Внешний вид»: the living layer FIRST (unification spec U1/S3: «Живой
 * слой» первой строкой; the v12 spec 08 §4 keeps it adjacent to motion —
 * the wave decision puts the owner-facing switch on top), then theme
 * (3-state), language, density — all live-preview. */
function AppearanceSection() {
  const t = useT();
  const live = useLiveLayer();
  const { presetChoice, setPreset } = useTheme();
  const { lang, setLang } = useI18n();
  const { density, setDensity } = useDensity();

  return (
    <HubSection id="appearance" title={t("settings.hub.appearanceTitle")}>
      {/* «Живой слой» first row (spec U1; 07m §1: Полный / Спокойный /
       * Выключен; the DEFAULT is «Полный» — owner resolution 2026-10-07,
       * supersedes the АРХКОМ union rule §1.6 calm default). W1a wired it to
       * the veins background: this control drives the SAME store the engine
       * reads (lib/liveLayerStore, persisted `vesmaro.live`) — «одно
       * состояние, два управления» (§0/§4.3). */}
      <SegmentedControl<LiveLayer>
        label={t("settings.hub.livingLabel")}
        labelId="settings-living-label"
        hint={t("settings.hub.livingHint")}
        hintId="settings-living-hint"
        value={live}
        onChange={setLiveLayer}
        options={[
          { value: "live", label: t("settings.hub.livingFull") },
          { value: "calm", label: t("settings.hub.livingCalm") },
          { value: "off", label: t("settings.hub.livingOff") },
        ]}
      />
      {/* Presets brief §1: ONE «Оформление» control over the whole registry
       * (Системная · Колодец · Жила · Созвездия · Береста · Просвет) — it
       * replaces the old dark/light pair and closes the UX-audit A2 frame
       * (scattered theme controls). `wrap` lets six labels reflow on
       * narrow screens while staying ONE control (one state, the
       * provider's). The top-bar toggle stays the fast family flip —
       * theme-provider documents the preset-vs-family storage model. */}
      <SegmentedControl
        label={t("settings.hub.themeLabel")}
        labelId="settings-theme-label"
        hint={t("settings.hub.themeHint")}
        hintId="settings-theme-hint"
        value={presetChoice}
        onChange={setPreset}
        wrap
        options={THEME_PRESETS.map((preset) => ({
          value: preset.id,
          label: t(preset.labelKey),
        }))}
      />
      <SegmentedControl
        label={t("settings.hub.langLabel")}
        labelId="settings-lang-label"
        value={lang}
        onChange={setLang}
        options={LANGUAGES.map((value) => ({
          value,
          label: value.toUpperCase(),
        }))}
      />
      <SegmentedControl
        label={t("settings.hub.densityLabel")}
        labelId="settings-density-label"
        hint={`${t("settings.hub.densityHint")} ${t("settings.hub.appliesEverywhere")}`}
        hintId="settings-density-hint"
        value={density}
        onChange={setDensity}
        options={DENSITIES.map((value) => ({
          value,
          label: t(
            value === "comfortable"
              ? "settings.hub.densityComfortable"
              : "settings.hub.densityCompact",
          ),
        }))}
      />
      <NotCustomizable
        verdicts={[
          t("settings.hub.verdict.fonts"),
          t("settings.hub.verdict.contemplative"),
        ]}
      />
      {/* U6: below ≥1280 the «Зеркало» rail is hidden — the same preview
       * component mounts INLINE here (one component, two mounts; the rail
       * owns the wide viewport). */}
      <SettingsMirror className="max-w-[480px] xl:hidden" />
    </HubSection>
  );
}

/** «Поведение»: the `vesmaro.motion` regime and the onboarding replay. The
 * living-layer switch moved to the FIRST row of «Внешний вид» (U1/S3). */
function BehaviorSection() {
  const t = useT();
  const motion = useMotion();
  const [replayed, setReplayed] = useState(false);

  return (
    <HubSection id="behavior" title={t("settings.hub.behaviorTitle")}>
      <SegmentedControl<Motion>
        label={t("settings.hub.motionLabel")}
        labelId="settings-motion-label"
        hint={t("settings.hub.motionHint")}
        hintId="settings-motion-hint"
        value={motion}
        onChange={setMotion}
        options={MOTIONS.map((value) => ({
          value,
          label: t(
            value === "system"
              ? "settings.hub.motionSystem"
              : "settings.hub.motionReduced",
          ),
        }))}
      />
      <div className="space-y-1">
        <Button
          variant="outline"
          size="sm"
          onClick={() => {
            resetOnboardingHint();
            setReplayed(true);
          }}
        >
          {t("settings.hub.onboardingReplay")}
        </Button>
        {replayed ? (
          <p role="status" className="text-xs text-foreground-secondary">
            {t("settings.hub.onboardingReplayed")}
          </p>
        ) : null}
      </div>
      <NotCustomizable
        verdicts={[
          t("settings.hub.verdict.confirms"),
          t("settings.hub.verdict.scrolls"),
          t("settings.hub.verdict.updateBanner"),
          t("settings.hub.verdict.hotkeys"),
          t("settings.hub.verdict.panels"),
          t("settings.hub.verdict.search"),
          t("settings.hub.verdict.crumbs"),
        ]}
      />
    </HubSection>
  );
}

/** «Доска»: the shared board-style state with the honest deferred hint. */
function BoardSection() {
  const t = useT();
  const [boardStyle] = useBoardStyle();

  return (
    <HubSection id="board" title={t("settings.hub.boardTitle")}>
      <SegmentedControl
        label={t("settings.hub.boardStyleLabel")}
        labelId="settings-board-style-label"
        hint={t("settings.hub.boardStyleHint")}
        hintId="settings-board-style-hint"
        value={boardStyle}
        onChange={setBoardStyle}
        options={[
          { value: "groups", label: t("tasks.board.styleGroups") },
          { value: "classic", label: t("tasks.board.styleClassic") },
        ]}
      />
      <NotCustomizable
        verdicts={[
          t("settings.hub.verdict.groups"),
          t("settings.hub.verdict.dnd"),
          t("settings.hub.verdict.filters"),
        ]}
      />
    </HubSection>
  );
}

/** «Навигация»: the sidebar rail state (one state with the sidebar button).
 * Reads the EFFECTIVE value — the same `useSidebarCollapsedEffective` the
 * Shell panel consumes — so with no stored choice on a 768–1279 desktop the
 * control already shows «Свёрнут» while the Shell rides the 56px rail (the
 * flat `?? false` fallback here contradicted the panel, review round). The
 * write path is the plain explicit set. */
function NavigationSection() {
  const t = useT();
  const collapsed = useSidebarCollapsedEffective();

  return (
    <HubSection id="navigation" title={t("settings.hub.navigationTitle")}>
      <SegmentedControl
        label={t("settings.hub.sidebarLabel")}
        labelId="settings-sidebar-label"
        hint={t("settings.hub.sidebarHint")}
        hintId="settings-sidebar-hint"
        value={collapsed ? "collapsed" : "expanded"}
        onChange={(value) => setSidebarCollapsed(value === "collapsed")}
        options={[
          { value: "expanded", label: t("settings.hub.sidebarExpanded") },
          { value: "collapsed", label: t("settings.hub.sidebarCollapsed") },
        ]}
      />
      <NotCustomizable
        verdicts={[
          t("settings.hub.verdict.viewRoute"),
          t("settings.hub.verdict.domains"),
        ]}
      />
    </HubSection>
  );
}

/**
 * «Устройства»: a POINTER, not a copy (UI-23 §0 — the hub links, the
 * domain page owns). Device access management (ADR 0012 Amendment §A.7 —
 * revoke + per-device granule grants, the owner's «давать и забирать
 * доступы») lives on /system/devices; the section routes there with one
 * honest line about what is managed behind the link.
 */
function DevicesLinkSection() {
  const t = useT();
  return (
    <HubSection id="devices" title={t("settings.hub.devicesTitle")}>
      <p className="text-sm text-foreground-secondary">
        {t("settings.hub.devicesHint")}
      </p>
      <Link
        to="/system/devices"
        className="inline-flex items-center gap-1.5 rounded-md border border-border-subtle bg-elevated px-3 py-1.5 text-sm font-medium transition-colors duration-instant hover:border-border-iris hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-iris-bright"
      >
        {t("settings.hub.devicesCta")}
      </Link>
    </HubSection>
  );
}
