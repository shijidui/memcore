import { type FormEvent, type RefObject, memo, useEffect, useState } from "react";
import { Loader2, Plus, Search, SlidersHorizontal, X } from "lucide-react";
import { t } from "../i18n";
import type { Lang, SearchData, SearchMode } from "../types";

export type CommandMode = "search" | "capture";

interface CommandCapsuleProps {
  lang: Lang;
  mode: CommandMode;
  syncQuery: { text: string; seq: number };
  clearQuickSeq: number;
  cwdText: string;
  searchMode: SearchMode;
  topK: number;
  debugOpen: boolean;
  searching: boolean;
  quickBusy: boolean;
  searchRes: SearchData | null;
  searchInputRef: RefObject<HTMLInputElement | null>;
  onModeChange: (mode: CommandMode) => void;
  onCwdChange: (val: string) => void;
  onSearchModeChange: (val: SearchMode) => void;
  onTopKChange: (val: number) => void;
  onToggleDebug: () => void;
  onSubmitSearch: (query: string) => void;
  onClearSearch: () => void;
  onSubmitQuick: (fact: string) => void;
  onOpenFullCreate: (initialFact: string) => void;
}

export const CommandCapsule = memo(function CommandCapsule({
  lang,
  mode,
  syncQuery,
  clearQuickSeq,
  cwdText,
  searchMode,
  topK,
  debugOpen,
  searching,
  quickBusy,
  searchRes,
  searchInputRef,
  onModeChange,
  onCwdChange,
  onSearchModeChange,
  onTopKChange,
  onToggleDebug,
  onSubmitSearch,
  onClearSearch,
  onSubmitQuick,
  onOpenFullCreate,
}: CommandCapsuleProps) {
  // Local draft state keeps typing isolated inside CommandCapsule (zero page/card re-renders per keystroke)
  const [queryText, setQueryText] = useState(syncQuery.text);
  const [quickText, setQuickText] = useState("");

  useEffect(() => {
    if (syncQuery.seq > 0) {
      setQueryText(syncQuery.text);
    }
  }, [syncQuery.seq, syncQuery.text]);

  useEffect(() => {
    if (clearQuickSeq > 0) {
      setQuickText("");
    }
  }, [clearQuickSeq]);

  const showClear = Boolean(searchRes || queryText.trim());

  function handleSearchForm(e: FormEvent) {
    e.preventDefault();
    onSubmitSearch(queryText);
  }

  function handleQuickForm(e: FormEvent) {
    e.preventDefault();
    onSubmitQuick(quickText);
  }

  return (
    <div className="mc-command-shell p-1.5 sm:p-2">
      {mode === "search" ? (
        <form onSubmit={handleSearchForm} className="space-y-0">
          <div className="flex flex-col sm:flex-row sm:items-center gap-2">
            <div className="hidden sm:inline-flex mc-mode-switch" role="group" aria-label="Command mode">
              <button
                type="button"
                className="mc-mode-btn"
                aria-pressed={mode === "search"}
                onClick={() => onModeChange("search")}
              >
                {t(lang, "cmdSearchTab")}
              </button>
              <button
                type="button"
                className="mc-mode-btn"
                aria-pressed={false}
                onClick={() => onModeChange("capture")}
              >
                {t(lang, "cmdCaptureTab")}
              </button>
            </div>

            <div className="relative flex-1 min-w-0 flex items-center">
              {searching ? (
                <Loader2
                  className="w-4 h-4 text-[var(--accent)] absolute left-2.5 pointer-events-none animate-spin"
                  aria-hidden="true"
                />
              ) : (
                <Search
                  className="w-4 h-4 text-[var(--fg-muted)] absolute left-2.5 pointer-events-none"
                  aria-hidden="true"
                />
              )}
              <input
                ref={searchInputRef}
                type="search"
                className="mc-command-input w-full bg-transparent text-[14.5px] text-[var(--fg)] placeholder:text-[var(--fg-muted)] focus:outline-none pl-9 pr-11 py-2"
                placeholder={t(lang, "searchPlaceholder")}
                value={queryText}
                onChange={(e) => setQueryText(e.target.value)}
              />
              {!queryText && (
                <span className="mc-kbd hidden sm:inline-flex absolute right-2 pointer-events-none">
                  ⌘K
                </span>
              )}
            </div>

            <div className="flex items-center justify-between sm:justify-end gap-1.5 shrink-0">
              <div className="inline-flex sm:hidden mc-mode-switch" role="group" aria-label="Command mode">
                <button
                  type="button"
                  className="mc-mode-btn"
                  aria-pressed={mode === "search"}
                  onClick={() => onModeChange("search")}
                >
                  {t(lang, "cmdSearchTab")}
                </button>
                <button
                  type="button"
                  className="mc-mode-btn"
                  aria-pressed={false}
                  onClick={() => onModeChange("capture")}
                >
                  {t(lang, "cmdCaptureTab")}
                </button>
              </div>

              <div className="flex items-center gap-1.5">
                {showClear && (
                  <button
                    type="button"
                    className="mc-btn mc-btn-ghost !px-2 !py-1.5 text-xs"
                    onClick={() => {
                      setQueryText("");
                      onClearSearch();
                    }}
                    aria-label={t(lang, "clearSearch")}
                  >
                    <X className="w-3.5 h-3.5" aria-hidden="true" />
                    <span className="sr-only">{t(lang, "clearSearch")}</span>
                  </button>
                )}

                {/* Never disabled while searching so a second Enter submit supersedes in-flight queries cleanly */}
                <button
                  type="submit"
                  className="mc-btn mc-btn-primary !py-1.5 !px-4 text-xs"
                  aria-busy={searching ? "true" : undefined}
                >
                  {t(lang, "searchBtn")}
                </button>

                <button
                  type="button"
                  className={`mc-btn ${debugOpen ? "mc-pill-accent" : "mc-btn-ghost"} !px-2.5 !py-1.5 text-xs`}
                  aria-expanded={debugOpen}
                  aria-label={t(lang, "advancedToggle")}
                  title={t(lang, "advancedToggle")}
                  onClick={onToggleDebug}
                >
                  <SlidersHorizontal className="w-3.5 h-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>
          </div>

          {/* Collapsible Debug / Hook Trace Drawer — strictly inert when closed (zero hidden Tab stops) */}
          <div
            className="mc-collapse"
            data-open={debugOpen ? "true" : "false"}
            aria-hidden={!debugOpen}
            inert={!debugOpen}
          >
            <div className="mc-collapse-inner">
              <div className="mt-2.5 pt-3 px-2 pb-1 border-t border-[var(--border)] space-y-3">
                <div className="flex flex-wrap items-center gap-2.5 text-xs">
                  <div className="inline-flex rounded-full border border-[var(--border)] bg-[var(--bg-subtle)] p-0.5">
                    {(["explicit", "hook"] as const).map((m) => (
                      <button
                        key={m}
                        type="button"
                        onClick={() => {
                          onSearchModeChange(m);
                          if (m === "hook" && topK > 3) onTopKChange(3);
                          if (m === "explicit" && topK === 3) onTopKChange(10);
                        }}
                        className={`px-3 py-1 rounded-full text-xs font-medium cursor-pointer transition-colors ${
                          searchMode === m
                            ? "bg-[var(--bg-card)] text-[var(--fg)] shadow-xs"
                            : "text-[var(--fg-muted)] hover:text-[var(--fg)]"
                        }`}
                      >
                        {m === "explicit" ? t(lang, "modeExplicit") : t(lang, "modeHook")}
                      </button>
                    ))}
                  </div>

                  <input
                    type="text"
                    className="mc-input !w-auto flex-1 min-w-[200px] !py-1.5 text-xs"
                    placeholder={t(lang, "cwdPlaceholder")}
                    value={cwdText}
                    onChange={(e) => onCwdChange(e.target.value)}
                  />

                  <label className="inline-flex items-center gap-1.5 text-[var(--fg-muted)] ml-auto">
                    <span>{t(lang, "topKLabel")}</span>
                    <select
                      className="mc-input !w-auto !py-1.5 text-xs"
                      value={topK}
                      onChange={(e) => onTopKChange(Number(e.target.value))}
                    >
                      {[3, 5, 10].map((k) => (
                        <option key={k} value={k}>
                          {k}
                        </option>
                      ))}
                    </select>
                  </label>
                </div>

                {searchRes && (
                  <div className="rounded-2xl bg-[var(--bg)] border border-[var(--border)] px-3.5 py-2.5 text-[11px] font-mono text-[var(--fg-secondary)] space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2 text-[var(--fg-muted)]">
                      <span className="font-sans font-medium text-[var(--fg-secondary)]">
                        {t(lang, "explainTitle")}
                      </span>
                      <span className="tabular-nums">
                        {searchRes.trace.mode} · {searchRes.trace.elapsed_ms}ms · pruned {searchRes.trace.policy_pruned}
                      </span>
                    </div>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-1 pt-1">
                      <div>mode: {searchRes.mode} ({searchRes.trace.mode})</div>
                      <div>skip_reason: {searchRes.trace.skip_reason || "none"}</div>
                      <div>query_entities: {searchRes.trace.query_entities.join(", ") || "—"}</div>
                      <div>cwd_entities: {searchRes.trace.cwd_entities.join(", ") || "—"}</div>
                      <div className="sm:col-span-2 break-all">
                        tokens: {searchRes.trace.query_tokens.join(" ") || "—"}
                      </div>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        </form>
      ) : (
        <form onSubmit={handleQuickForm} className="flex flex-col sm:flex-row sm:items-center gap-2">
          <div className="hidden sm:inline-flex mc-mode-switch" role="group" aria-label="Command mode">
            <button
              type="button"
              className="mc-mode-btn"
              aria-pressed={false}
              onClick={() => onModeChange("search")}
            >
              {t(lang, "cmdSearchTab")}
            </button>
            <button
              type="button"
              className="mc-mode-btn"
              aria-pressed={mode === "capture"}
              onClick={() => onModeChange("capture")}
            >
              {t(lang, "cmdCaptureTab")}
            </button>
          </div>

          <div className="relative flex-1 min-w-0 flex items-center">
            <Plus
              className="w-4 h-4 text-[var(--accent)] absolute left-2.5 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="text"
              className="mc-command-input w-full bg-transparent text-[14.5px] text-[var(--fg)] placeholder:text-[var(--fg-muted)] focus:outline-none pl-9 pr-3 py-2"
              placeholder={t(lang, "quickNotePlaceholder")}
              value={quickText}
              onChange={(e) => setQuickText(e.target.value)}
            />
          </div>

          <div className="flex items-center justify-between sm:justify-end gap-1.5 shrink-0">
            <div className="inline-flex sm:hidden mc-mode-switch" role="group" aria-label="Command mode">
              <button
                type="button"
                className="mc-mode-btn"
                aria-pressed={false}
                onClick={() => onModeChange("search")}
              >
                {t(lang, "cmdSearchTab")}
              </button>
              <button
                type="button"
                className="mc-mode-btn"
                aria-pressed={mode === "capture"}
                onClick={() => onModeChange("capture")}
              >
                {t(lang, "cmdCaptureTab")}
              </button>
            </div>

            <div className="flex items-center gap-1.5">
              {quickText.trim() && (
                <button
                  type="button"
                  className="mc-btn mc-btn-ghost !py-1.5 !px-3 text-xs"
                  onClick={() => {
                    const text = quickText.trim();
                    setQuickText("");
                    onOpenFullCreate(text);
                  }}
                >
                  {t(lang, "quickNoteFull")}
                </button>
              )}
              <button
                type="submit"
                className="mc-btn mc-btn-primary !py-1.5 !px-4 text-xs"
                disabled={quickBusy || !quickText.trim()}
              >
                {t(lang, "quickNoteSave")}
              </button>
            </div>
          </div>
        </form>
      )}
    </div>
  );
});
