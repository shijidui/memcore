import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  BookOpen,
  Languages,
  LogOut,
  Monitor,
  Moon,
  Plus,
  RefreshCw,
  Settings,
  Sliders,
  Sun,
  User,
} from "lucide-react";
import { t } from "../i18n";
import type { HealthData, Lang, NavTab, ThemeMode } from "../types";

interface TopNavProps {
  lang: Lang;
  theme: ThemeMode;
  tab: NavTab;
  health: HealthData | null;
  pendingProposals: number;
  failCount: number;
  refreshing: boolean;
  onSelectTab: (tab: NavTab) => void;
  onOpenCreate: () => void;
  onToggleLang: () => void;
  onSelectTheme: (mode: ThemeMode) => void;
  onRefresh: () => void;
  onRequestExit: () => void;
}

function formatIdle(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

export function TopNav({
  lang,
  theme,
  tab,
  health,
  pendingProposals,
  failCount,
  refreshing,
  onSelectTab,
  onOpenCreate,
  onToggleLang,
  onSelectTheme,
  onRefresh,
  onRequestExit,
}: TopNavProps) {
  const [statusOpen, setStatusOpen] = useState(false);
  const [appearanceOpen, setAppearanceOpen] = useState(false);

  const statusWrapRef = useRef<HTMLDivElement>(null);
  const appearanceWrapRef = useRef<HTMLDivElement>(null);
  const navTrackRef = useRef<HTMLDivElement>(null);
  const sliderRef = useRef<HTMLSpanElement>(null);
  const tabBtnRefs = useRef<Record<NavTab, HTMLButtonElement | null>>({
    memories: null,
    profile: null,
    settings: null,
  });

  // Measure active tab and slide capsule indicator via CSSOM custom properties (CSP-safe)
  useLayoutEffect(() => {
    const syncSlider = () => {
      const track = navTrackRef.current;
      const slider = sliderRef.current;
      const activeBtn = tabBtnRefs.current[tab];
      if (!track || !slider || !activeBtn) return;
      const x = activeBtn.offsetLeft;
      const w = activeBtn.offsetWidth;
      slider.style.setProperty("--pill-x", `${x}px`);
      slider.style.setProperty("--pill-w", `${w}px`);
      slider.style.setProperty("--pill-o", "1");
    };
    syncSlider();
    if (typeof ResizeObserver === "undefined" || !navTrackRef.current) return;
    const ro = new ResizeObserver(syncSlider);
    ro.observe(navTrackRef.current);
    return () => ro.disconnect();
  }, [tab, lang, pendingProposals, failCount]);

  // Dismiss popovers on outside pointerdown or Escape
  useEffect(() => {
    if (!statusOpen && !appearanceOpen) return;
    function onPointerDown(e: MouseEvent) {
      const target = e.target as Node;
      if (statusOpen && statusWrapRef.current && !statusWrapRef.current.contains(target)) {
        setStatusOpen(false);
      }
      if (appearanceOpen && appearanceWrapRef.current && !appearanceWrapRef.current.contains(target)) {
        setAppearanceOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setStatusOpen(false);
        setAppearanceOpen(false);
      }
    }
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [statusOpen, appearanceOpen]);

  const statusColorClass =
    health?.daemon === "online"
      ? "text-[var(--ok)] bg-[var(--ok)]"
      : health?.daemon === "offline"
      ? "text-[var(--warn)] bg-[var(--warn)]"
      : "text-[var(--accent)] bg-[var(--accent)]";

  const statusShortLabel =
    health?.daemon === "online"
      ? t(lang, "statusOnlineShort")
      : health?.daemon === "offline"
      ? t(lang, "statusOfflineShort")
      : t(lang, "statusLexicalShort");

  const navItems: { id: NavTab; label: string; icon: typeof BookOpen; badge?: number; alertDot?: boolean }[] = [
    { id: "memories", label: t(lang, "navMemories"), icon: BookOpen },
    { id: "profile", label: t(lang, "navProfile"), icon: User, badge: pendingProposals || undefined },
    { id: "settings", label: t(lang, "navSettings"), icon: Settings, alertDot: failCount > 0 },
  ];

  const ThemeIcon = theme === "dark" ? Moon : theme === "light" ? Sun : Monitor;

  return (
    <>
      <header className="mc-topbar">
        <div className="mc-topbar-inner">
          {/* Left: Bespoke Brand + Quiet Kernel Heartbeat Popover */}
          <div className="relative flex items-center gap-2" ref={statusWrapRef}>
            <button
              type="button"
              onClick={() => {
                setAppearanceOpen(false);
                setStatusOpen((v) => !v);
              }}
              aria-expanded={statusOpen}
              aria-haspopup="menu"
              aria-label={t(lang, "moreMenu")}
              className="mc-glass-capsule inline-flex items-center gap-2.5 pl-3 pr-3.5 py-1.5 cursor-pointer transition-colors hover:border-[var(--border-strong)]"
            >
              <svg
                width="19"
                height="19"
                viewBox="0 0 24 24"
                fill="none"
                className="shrink-0"
                aria-hidden="true"
              >
                <circle cx="12" cy="12" r="9.25" stroke="currentColor" strokeOpacity="0.28" strokeWidth="1.3" />
                <circle cx="12" cy="12" r="4.6" stroke="var(--accent)" strokeWidth="1.5" />
                <circle cx="12" cy="12" r="1.5" fill="var(--accent)" />
                <circle cx="18.2" cy="7.4" r="1.3" fill="currentColor" fillOpacity="0.65" />
              </svg>
              <span className="mc-serif text-[16px] font-medium tracking-[-0.025em] text-[var(--fg)] leading-none">
                {t(lang, "appName")}
              </span>
              <span className="h-3.5 w-px bg-[var(--border-strong)] mx-0.5 hidden sm:inline-block" aria-hidden="true" />
              <span className="inline-flex items-center gap-1.5">
                <span
                  className={`mc-pulse-dot ${statusColorClass}`}
                  data-live={health?.daemon === "online" || health?.daemon === "disabled" ? "true" : "false"}
                  aria-hidden="true"
                />
                <span className="hidden lg:inline text-[11.5px] text-[var(--fg-muted)] font-normal">
                  {statusShortLabel}
                </span>
              </span>
            </button>

            {statusOpen && (
              <div role="menu" className="mc-popover-menu left-0 space-y-1">
                <div className="px-3 py-2 space-y-1">
                  <div className="flex items-center justify-between gap-3 text-xs">
                    <span className="inline-flex items-center gap-2 font-medium text-[var(--fg)]">
                      <span className={`mc-pulse-dot ${statusColorClass}`} aria-hidden="true" />
                      {statusShortLabel}
                    </span>
                  </div>
                  {health && (
                    <div className="flex items-center justify-between text-[11px] text-[var(--fg-muted)]">
                      <span>{t(lang, "sessionIdleLabel")}</span>
                      <span className="font-mono tabular-nums">{formatIdle(health.idle_seconds)}</span>
                    </div>
                  )}
                </div>
                <hr className="mc-rule my-1" />
                <button
                  type="button"
                  role="menuitem"
                  className="mc-btn mc-btn-ghost w-full justify-start !rounded-xl !py-2 !px-3 text-xs"
                  disabled={refreshing}
                  onClick={() => {
                    setStatusOpen(false);
                    onRefresh();
                  }}
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin" : ""}`} aria-hidden="true" />
                  <span>{t(lang, "refresh")}</span>
                </button>
                <button
                  type="button"
                  role="menuitem"
                  className="mc-btn mc-btn-ghost w-full justify-start !rounded-xl !py-2 !px-3 text-xs text-[var(--danger)]"
                  onClick={() => {
                    setStatusOpen(false);
                    onRequestExit();
                  }}
                >
                  <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{t(lang, "exit")}</span>
                </button>
              </div>
            )}
          </div>

          {/* Center: Floating Glass Capsule Navigation (Desktop) */}
          <nav
            aria-label="Main navigation"
            className="hidden md:inline-flex mc-glass-capsule"
          >
            <div ref={navTrackRef} className="mc-nav-track">
              <span ref={sliderRef} className="mc-nav-slider" aria-hidden="true" />
              {navItems.map((item) => {
                const Icon = item.icon;
                const active = tab === item.id;
                return (
                  <button
                    key={item.id}
                    ref={(el) => {
                      tabBtnRefs.current[item.id] = el;
                    }}
                    type="button"
                    onClick={() => onSelectTab(item.id)}
                    aria-current={active ? "page" : undefined}
                    className="mc-nav-tab"
                  >
                    <Icon className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                    <span>{item.label}</span>
                    {item.badge !== undefined && (
                      <span className="mc-pill mc-pill-accent !py-0 !px-1.5 text-[11px] tabular-nums">
                        {item.badge}
                      </span>
                    )}
                    {item.alertDot && (
                      <span
                        className="w-2 h-2 rounded-full bg-[var(--danger)] shrink-0"
                        aria-label="Needs attention"
                      />
                    )}
                  </button>
                );
              })}
            </div>
          </nav>

          {/* Right: New Memory + Quiet Appearance / Language Trigger */}
          <div className="relative flex items-center gap-2" ref={appearanceWrapRef}>
            <button
              type="button"
              className="mc-btn mc-btn-primary !py-1.5 !px-3.5 text-xs"
              onClick={onOpenCreate}
            >
              <Plus className="w-3.5 h-3.5" aria-hidden="true" />
              <span>{t(lang, "newMemory")}</span>
            </button>

            <button
              type="button"
              className="mc-glass-capsule inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-[var(--fg-secondary)] hover:text-[var(--fg)] cursor-pointer transition-colors"
              aria-label={t(lang, "appearanceMenu")}
              aria-expanded={appearanceOpen}
              aria-haspopup="menu"
              onClick={() => {
                setStatusOpen(false);
                setAppearanceOpen((v) => !v);
              }}
            >
              <ThemeIcon className="w-3.5 h-3.5" aria-hidden="true" />
              <Sliders className="w-3 h-3 opacity-65 hidden sm:inline" aria-hidden="true" />
            </button>

            {appearanceOpen && (
              <div role="menu" className="mc-popover-menu right-0 space-y-2 p-2.5">
                <div className="px-1 text-[11px] font-medium text-[var(--fg-muted)]">
                  {t(lang, "appearanceMenu")}
                </div>
                <div className="grid grid-cols-3 gap-1 p-1 rounded-xl bg-[var(--bg-subtle)] border border-[var(--border)]">
                  {(
                    [
                      ["system", Monitor, t(lang, "themeSystem")],
                      ["light", Sun, t(lang, "themeLight")],
                      ["dark", Moon, t(lang, "themeDark")],
                    ] as const
                  ).map(([mode, Icon, label]) => (
                    <button
                      key={mode}
                      type="button"
                      aria-pressed={theme === mode}
                      onClick={() => onSelectTheme(mode)}
                      className={`py-1.5 px-2 rounded-lg flex flex-col items-center justify-center gap-1 text-[11px] cursor-pointer transition-colors ${
                        theme === mode
                          ? "bg-[var(--bg-card)] text-[var(--fg)] shadow-xs font-medium"
                          : "text-[var(--fg-muted)] hover:text-[var(--fg)]"
                      }`}
                    >
                      <Icon className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>
                <hr className="mc-rule" />
                <button
                  type="button"
                  role="menuitem"
                  className="mc-btn mc-btn-ghost w-full justify-between !rounded-xl !py-1.5 !px-2.5 text-xs"
                  onClick={() => {
                    onToggleLang();
                    setAppearanceOpen(false);
                  }}
                >
                  <span className="inline-flex items-center gap-2">
                    <Languages className="w-3.5 h-3.5" aria-hidden="true" />
                    <span>{lang === "en" ? "切换中文" : "Switch to English"}</span>
                  </span>
                  <span className="font-mono text-[11px] text-[var(--fg-muted)]">
                    {lang === "en" ? "中文" : "EN"}
                  </span>
                </button>
              </div>
            )}
          </div>
        </div>
      </header>

      {/* Mobile Floating Bottom Capsule Dock */}
      <nav aria-label="Mobile navigation" className="md:hidden mc-mobile-dock mc-glass-capsule p-1">
        <div className="flex items-center gap-1">
          {navItems.map((item) => {
            const Icon = item.icon;
            const active = tab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onSelectTab(item.id)}
                aria-current={active ? "page" : undefined}
                className={`inline-flex items-center gap-1.5 px-3.5 py-2 rounded-full text-xs font-medium cursor-pointer transition-colors ${
                  active
                    ? "bg-[var(--bg-card)] text-[var(--fg)] shadow-xs"
                    : "text-[var(--fg-secondary)]"
                }`}
              >
                <Icon className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{item.label}</span>
                {item.badge !== undefined && (
                  <span className="mc-pill mc-pill-accent !py-0 !px-1.5 text-[10px] tabular-nums">
                    {item.badge}
                  </span>
                )}
                {item.alertDot && (
                  <span className="w-1.5 h-1.5 rounded-full bg-[var(--danger)]" aria-hidden="true" />
                )}
              </button>
            );
          })}
        </div>
      </nav>
    </>
  );
}
