import { useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  Cpu,
  GitBranch,
  RotateCcw,
  Shield,
  Sparkles,
} from "lucide-react";
import { hintLabel, t } from "../i18n";
import type { ClientStatus, HealthData, Lang, OverviewData, UndoRecord } from "../types";

interface SettingsPageProps {
  lang: Lang;
  health: HealthData | null;
  overview: OverviewData | null;
  undoList: UndoRecord[];
  onRequestRestore: (record: UndoRecord) => void;
}

function renderInlineCode(text: string) {
  const parts = text.split(/(`[^`]+`)/g);
  return parts.map((part, i) =>
    part.startsWith("`") && part.endsWith("`") && part.length > 2 ? (
      <code key={i} className="mc-inline-code">
        {part.slice(1, -1)}
      </code>
    ) : (
      <span key={i}>{part}</span>
    )
  );
}

function clientBadge(lang: Lang, status: ClientStatus): { cls: string; dot: string; label: string } {
  if (status === "connected") {
    return { cls: "mc-pill-ok", dot: "bg-[var(--ok)]", label: t(lang, "clientConnected") };
  }
  if (status === "partial") {
    return { cls: "mc-pill-warn", dot: "bg-[var(--warn)]", label: t(lang, "clientPartial") };
  }
  return { cls: "", dot: "bg-[var(--fg-muted)]", label: t(lang, "clientNotConnected") };
}

export function SettingsPage({ lang, health, overview, undoList, onRequestRestore }: SettingsPageProps) {
  const counts = overview?.counts ?? { PASS: 0, WARN: 0, FAIL: 0 };
  const [diagToggled, setDiagToggled] = useState<boolean | null>(null);
  const diagOpen = diagToggled ?? counts.FAIL > 0;

  const cap = overview?.capabilities;
  const clients = overview?.clients;
  const isLexicalMode = health?.daemon === "disabled";

  const healthSummary =
    counts.FAIL > 0
      ? { pill: "mc-pill-danger", text: t(lang, "healthHasFail") }
      : isLexicalMode
      ? { pill: "mc-pill-ok", text: t(lang, "healthLexicalOk") }
      : counts.WARN === 0
      ? { pill: "mc-pill-ok", text: t(lang, "healthAllGood") }
      : { pill: "mc-pill-ok", text: t(lang, "healthHasWarn") };

  return (
    <div className="max-w-[980px] mx-auto px-5 sm:px-8 pt-8 pb-28 space-y-10">
      {/* Instrument Atelier Masthead */}
      <header className="space-y-3 border-b border-[var(--border)] pb-8">
        <div className="mc-eyebrow">{t(lang, "settingsEyebrow")}</div>
        <h1 className="mc-editorial-hero text-[36px] sm:text-[46px]">
          {t(lang, "settingsTitle")}
        </h1>
        <p className="text-[14px] text-[var(--fg-secondary)] leading-relaxed max-w-xl">
          {t(lang, "settingsSubtitle")}
        </p>
      </header>

      {/* 01 · Connected AI Clients */}
      {clients && (
        <section className="space-y-4">
          <div className="flex flex-col sm:flex-row sm:items-baseline justify-between gap-2">
            <div className="flex items-baseline gap-3">
              <span className="mc-numeral text-[22px]">01</span>
              <h2 className="mc-serif text-[22px] font-medium text-[var(--fg)]">{t(lang, "clientsTitle")}</h2>
            </div>
            <p className="text-xs text-[var(--fg-muted)]">{renderInlineCode(t(lang, "clientsHelp"))}</p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            {(
              [
                ["Antigravity", clients.antigravity],
                ["Codex", clients.codex],
                ["Claude Code", clients.claude],
              ] as const
            ).map(([label, st]) => {
              const badge = clientBadge(lang, st);
              return (
                <div key={label} className="mc-card px-5 py-5 flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <span className={`w-2 h-2 rounded-full shrink-0 ${badge.dot}`} aria-hidden="true" />
                    <span className="text-[14.5px] font-medium text-[var(--fg)] truncate">{label}</span>
                  </div>
                  <span className={`mc-pill ${badge.cls} shrink-0`}>{badge.label}</span>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* 02 · Explicit Local-First Boundaries */}
      <section className="space-y-4 pt-2 border-t border-[var(--border)]">
        <div className="flex items-baseline gap-3 pt-4">
          <span className="mc-numeral text-[22px]">02</span>
          <h2 className="mc-serif text-[22px] font-medium text-[var(--fg)]">{t(lang, "capabilitiesTitle")}</h2>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div className="mc-card p-6 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <Shield className="w-4 h-4 text-[var(--accent)]" aria-hidden="true" />
                <span className="text-[15px] font-medium text-[var(--fg)]">{t(lang, "capIngest")}</span>
              </div>
              <span className={`mc-pill ${cap?.ingest_enabled ? "mc-pill-ok" : ""}`}>
                {cap?.ingest_enabled ? t(lang, "enabled") : t(lang, "disabled")}
              </span>
            </div>
            <p className="text-[13px] text-[var(--fg-secondary)] leading-relaxed">{t(lang, "capIngestDesc")}</p>
            {cap?.ingest_sources && cap.ingest_sources.length > 0 && (
              <div className="text-[11px] font-mono text-[var(--fg-muted)] pt-1">
                {cap.ingest_sources.join(" · ")}
              </div>
            )}
          </div>

          <div className="mc-card p-6 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <Sparkles className="w-4 h-4 text-[var(--accent)]" aria-hidden="true" />
                <span className="text-[15px] font-medium text-[var(--fg)]">{t(lang, "capLlm")}</span>
              </div>
              <span className={`mc-pill ${cap?.llm_enabled ? "mc-pill-ok" : ""}`}>
                {cap?.llm_enabled ? t(lang, "enabled") : t(lang, "disabled")}
              </span>
            </div>
            <p className="text-[13px] text-[var(--fg-secondary)] leading-relaxed">{t(lang, "capLlmDesc")}</p>
          </div>

          <div className="mc-card p-6 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <GitBranch className="w-4 h-4 text-[var(--accent)]" aria-hidden="true" />
                <span className="text-[15px] font-medium text-[var(--fg)]">{t(lang, "capGit")}</span>
              </div>
              <span className={`mc-pill ${cap?.git_enabled ? "mc-pill-ok" : ""}`}>
                {cap?.git_enabled
                  ? cap.git_auto_push
                    ? "commit + push"
                    : "local commit"
                  : t(lang, "disabled")}
              </span>
            </div>
            <p className="text-[13px] text-[var(--fg-secondary)] leading-relaxed">{t(lang, "capGitDesc")}</p>
          </div>

          <div className="mc-card p-6 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <Cpu className="w-4 h-4 text-[var(--accent)]" aria-hidden="true" />
                <span className="text-[15px] font-medium text-[var(--fg)]">{t(lang, "capDaemon")}</span>
              </div>
              <span
                className={`mc-pill ${
                  health?.daemon === "online"
                    ? "mc-pill-ok"
                    : health?.daemon === "offline"
                    ? "mc-pill-warn"
                    : ""
                }`}
              >
                {health?.daemon === "online"
                  ? t(lang, "online")
                  : health?.daemon === "offline"
                  ? t(lang, "offline")
                  : t(lang, "disabled")}
              </span>
            </div>
            <p className="text-[13px] text-[var(--fg-secondary)] leading-relaxed">{t(lang, "capDaemonDesc")}</p>
            <div className="text-[11px] font-mono text-[var(--fg-muted)] pt-1">
              {cap?.model_installed ? t(lang, "modelReady") : t(lang, "modelMissing")}
            </div>
          </div>
        </div>
      </section>

      {/* 03 · Kernel Diagnostics */}
      <section className="space-y-4 pt-2 border-t border-[var(--border)]">
        <div className="flex items-baseline gap-3 pt-4">
          <span className="mc-numeral text-[22px]">03</span>
          <h2 className="mc-serif text-[22px] font-medium text-[var(--fg)]">{t(lang, "healthTitle")}</h2>
        </div>

        <div className="mc-card overflow-hidden">
          <div className="px-6 py-4 flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-3 flex-wrap">
              <span className={`mc-pill ${healthSummary.pill}`}>{healthSummary.text}</span>
              {overview && (
                <span className="text-xs font-mono text-[var(--fg-muted)] tabular-nums">
                  {counts.PASS} PASS
                  {counts.WARN > 0 ? ` · ${counts.WARN} WARN` : ""}
                  {counts.FAIL > 0 ? ` · ${counts.FAIL} FAIL` : ""}
                </span>
              )}
            </div>
            <button
              type="button"
              className="mc-btn mc-btn-ghost !py-1.5 text-xs"
              aria-expanded={diagOpen}
              onClick={() => setDiagToggled(!diagOpen)}
            >
              <span>{diagOpen ? t(lang, "hideDiagnostics") : t(lang, "showDiagnostics")}</span>
              <ChevronDown
                className={`w-3.5 h-3.5 transition-transform duration-200 ${diagOpen ? "rotate-180" : ""}`}
                aria-hidden="true"
              />
            </button>
          </div>

          <div
            className="mc-collapse"
            data-open={diagOpen ? "true" : "false"}
            aria-hidden={!diagOpen}
            inert={!diagOpen}
          >
            <div className="mc-collapse-inner">
              <div className="divide-y divide-[var(--border)] border-t border-[var(--border)]">
                {(overview?.checks ?? []).map((chk) => {
                  const metricEntries = Object.entries(chk.metrics || {});
                  const hint = hintLabel(lang, chk.hint_key);
                  return (
                    <div
                      key={chk.name}
                      className="px-6 py-4 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5"
                    >
                      <div className="space-y-1.5 min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-xs font-medium font-mono text-[var(--fg)]">{chk.name}</span>
                          {metricEntries.map(([k, v]) => (
                            <span
                              key={k}
                              className="text-[11px] font-mono px-2 py-0.5 rounded-full bg-[var(--bg-subtle)] text-[var(--fg-secondary)] tabular-nums"
                            >
                              {k}={String(v)}
                            </span>
                          ))}
                        </div>
                        {hint && <p className="text-xs text-[var(--fg-muted)] leading-relaxed">{renderInlineCode(hint)}</p>}
                      </div>
                      <span
                        className={`mc-pill shrink-0 ${
                          chk.status === "PASS"
                            ? "mc-pill-ok"
                            : chk.status === "WARN"
                            ? "mc-pill-warn"
                            : "mc-pill-danger"
                        }`}
                      >
                        {chk.status}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* 04 · Retraction & Recovery Ledger */}
      <section className="space-y-4 pt-2 border-t border-[var(--border)]">
        <div className="flex items-baseline gap-3 pt-4">
          <span className="mc-numeral text-[22px]">04</span>
          <h2 className="mc-serif text-[22px] font-medium text-[var(--fg)]">{t(lang, "undoTitle")}</h2>
        </div>

        <div className="mc-card overflow-hidden">
          {undoList.length === 0 ? (
            <div className="px-6 py-8 text-xs text-[var(--fg-muted)]">{t(lang, "noUndoRecords")}</div>
          ) : (
            <div className="divide-y divide-[var(--border)]">
              {undoList.map((u) => (
                <div key={u.tx_id} className="px-6 py-4 flex flex-wrap items-center justify-between gap-3">
                  <div className="space-y-1 min-w-0">
                    <div className="flex items-center gap-2.5 flex-wrap">
                      <code className="text-xs font-mono font-medium text-[var(--fg)]">{u.mem_id}</code>
                      <span className="text-[11px] font-mono text-[var(--fg-muted)]">{u.doc_path}</span>
                    </div>
                    <div className="text-[11px] font-mono text-[var(--fg-muted)] tabular-nums">
                      {u.tx_id} · {u.ts}
                    </div>
                  </div>
                  {u.undone ? (
                    <span className="mc-pill mc-pill-ok">
                      <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
                      {t(lang, "restoredBadge")}
                    </span>
                  ) : (
                    <button
                      type="button"
                      className="mc-btn"
                      onClick={() => onRequestRestore(u)}
                    >
                      <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                      {t(lang, "restoreBtn")}
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
