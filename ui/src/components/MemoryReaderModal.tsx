import { type PointerEvent, useEffect, useId, useLayoutEffect, useRef } from "react";
import {
  ChevronLeft,
  ChevronRight,
  GitBranch,
  RotateCcw,
  Trash2,
  X,
} from "lucide-react";
import { t, typeLabel } from "../i18n";
import type { Lang, MemoryItem, TimelineData, UndoRecord } from "../types";

interface MemoryReaderModalProps {
  lang: Lang;
  item: MemoryItem | null;
  chain: TimelineData | null;
  debugOpen: boolean;
  morphTarget: boolean;
  currentIndex: number;
  totalCount: number;
  restoreRecord?: UndoRecord;
  onClose: () => void;
  onStep: (delta: -1 | 1) => void;
  onInspectId: (memId: string) => void;
  onFilterEntity: (entityId: string) => void;
  onRequestForget: (memId: string) => void;
  onRequestRestore: (record: UndoRecord) => void;
}

function MeterBar({ label, value }: { label: string; value: number }) {
  const fillRef = useRef<HTMLDivElement>(null);
  const pct = Math.max(0, Math.min(100, Math.round(value * 100)));

  useEffect(() => {
    if (fillRef.current) {
      fillRef.current.style.setProperty("--pct", `${pct}%`);
    }
  }, [pct]);

  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-[11px] font-mono">
        <span className="text-[var(--fg-muted)]">{label}</span>
        <span className="text-[var(--fg)] tabular-nums">{value.toFixed(2)}</span>
      </div>
      <div className="mc-meter">
        <div ref={fillRef} className="mc-meter-fill" />
      </div>
    </div>
  );
}

export function MemoryReaderModal({
  lang,
  item,
  chain,
  debugOpen,
  morphTarget,
  currentIndex,
  totalCount,
  restoreRecord,
  onClose,
  onStep,
  onInspectId,
  onFilterEntity,
  onRequestForget,
  onRequestRestore,
}: MemoryReaderModalProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const pressedOutsideRef = useRef(false);
  const headingId = useId();
  const prevIdRef = useRef<string | null>(null);

  // Sync native top-layer <dialog> open/close synchronously in layout phase so Ctrl/Cmd+K never hits an inert DOM
  useLayoutEffect(() => {
    const el = dialogRef.current;
    if (!el) return;
    if (item) {
      if (!el.open) {
        el.returnValue = "";
        el.showModal();
      }
      const stateKey = `${item.mem_id}|${item.status}`;
      if (prevIdRef.current !== stateKey) {
        prevIdRef.current = stateKey;
        headingRef.current?.focus({ preventScroll: true });
      }
    } else {
      prevIdRef.current = null;
      if (el.open) {
        el.returnValue = "";
        el.close();
      }
    }
  }, [item]);

  // Keyboard ← / → navigation between gallery memories while open
  useEffect(() => {
    if (!item || totalCount <= 1) return;
    function onKeyDown(e: KeyboardEvent) {
      const target = e.target as HTMLElement | null;
      if (!target || !dialogRef.current?.contains(target) || target.matches("input, textarea, select")) {
        return;
      }
      if (e.key === "ArrowLeft" && currentIndex > 0) {
        e.preventDefault();
        onStep(-1);
      } else if (e.key === "ArrowRight" && currentIndex >= 0 && currentIndex < totalCount - 1) {
        e.preventDefault();
        onStep(1);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [item, currentIndex, totalCount, onStep]);

  function isOutsideDialog(e: PointerEvent<HTMLDialogElement>, el: HTMLDialogElement): boolean {
    const r = el.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  }

  const upstreamIds = item && chain?.upstream[item.mem_id] ? chain.upstream[item.mem_id] : [];
  const downstreamIds = item && chain?.downstream[item.mem_id] ? chain.downstream[item.mem_id] : [];
  const canPrev = currentIndex > 0;
  const canNext = currentIndex >= 0 && currentIndex < totalCount - 1;

  return (
    <dialog
      ref={dialogRef}
      className="mc-reader-dialog"
      data-morph-target={morphTarget ? "true" : "false"}
      aria-labelledby={headingId}
      onPointerDown={(e) => {
        const el = dialogRef.current;
        pressedOutsideRef.current = Boolean(el && isOutsideDialog(e, el));
      }}
      onPointerUp={(e) => {
        const el = dialogRef.current;
        const wasOutside = pressedOutsideRef.current;
        pressedOutsideRef.current = false;
        if (wasOutside && el && isOutsideDialog(e, el)) {
          onClose();
        }
      }}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      {item && (
        <aside aria-label="Memory details" className="flex flex-col">
          {/* Top Editorial Bar */}
          <div className="px-6 sm:px-8 py-4 border-b border-[var(--border)] flex items-center justify-between gap-3">
            <div className="flex items-center gap-2 flex-wrap min-w-0">
              {item.memory_type && (
                <span className="mc-pill mc-pill-accent text-[11px]">
                  {typeLabel(lang, item.memory_type)}
                </span>
              )}
              <span
                className={`mc-pill text-[11px] ${
                  item.status === "active"
                    ? "mc-pill-ok"
                    : item.status === "retracted"
                    ? "mc-pill-danger"
                    : "mc-pill-warn"
                }`}
              >
                {item.status}
              </span>
              <time className="text-xs font-mono text-[var(--fg-muted)] tabular-nums ml-1">
                {item.doc_date}
              </time>
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              {totalCount > 1 && currentIndex >= 0 && (
                <div className="inline-flex items-center gap-1 mr-1">
                  <button
                    type="button"
                    className="mc-btn mc-btn-ghost !p-1.5"
                    disabled={!canPrev}
                    aria-label={t(lang, "readerPrev")}
                    onClick={() => onStep(-1)}
                  >
                    <ChevronLeft className="w-4 h-4" aria-hidden="true" />
                  </button>
                  <span className="text-[11px] font-mono text-[var(--fg-muted)] tabular-nums px-1">
                    {currentIndex + 1}/{totalCount}
                  </span>
                  <button
                    type="button"
                    className="mc-btn mc-btn-ghost !p-1.5"
                    disabled={!canNext}
                    aria-label={t(lang, "readerNext")}
                    onClick={() => onStep(1)}
                  >
                    <ChevronRight className="w-4 h-4" aria-hidden="true" />
                  </button>
                </div>
              )}

              <button
                type="button"
                className="mc-btn mc-btn-ghost !p-1.5"
                aria-label={t(lang, "close")}
                onClick={onClose}
              >
                <X className="w-4 h-4" aria-hidden="true" />
              </button>
            </div>
          </div>

          {/* Spacious Editorial Reading Body */}
          <div className="px-6 sm:px-9 py-7 space-y-6">
            {item.body_redacted ? (
              <div className="space-y-2 py-2">
                <h1
                  id={headingId}
                  ref={headingRef}
                  tabIndex={-1}
                  className="mc-serif text-[22px] font-medium text-[var(--fg)] focus:outline-none"
                >
                  {t(lang, "retractedBadge")}
                </h1>
                <p className="text-sm italic text-[var(--fg-muted)] leading-relaxed">
                  {t(lang, "retractedHidden")}
                </p>
              </div>
            ) : (
              <div className="space-y-3.5">
                <h1
                  id={headingId}
                  ref={headingRef}
                  tabIndex={-1}
                  className="mc-serif text-[24px] sm:text-[28px] font-medium tracking-[-0.025em] leading-[1.24] text-[var(--fg)] break-words focus:outline-none"
                >
                  {item.title || item.mem_id}
                </h1>
                <p className="text-[15px] text-[var(--fg-secondary)] leading-[1.82] whitespace-pre-wrap break-words">
                  {item.fact}
                </p>
              </div>
            )}

            {/* Architectural Metadata Plate */}
            <dl className="rounded-2xl bg-[var(--bg)] border border-[var(--border)] px-4 py-3.5 space-y-2 text-xs">
              <div className="flex items-baseline justify-between gap-4">
                <dt className="text-[var(--fg-muted)] shrink-0">{t(lang, "readerMetaId")}</dt>
                <dd className="font-mono text-[var(--fg)] break-all text-right">{item.mem_id}</dd>
              </div>
              {item.doc_path && (
                <div className="flex items-baseline justify-between gap-4">
                  <dt className="text-[var(--fg-muted)] shrink-0">{t(lang, "readerMetaFile")}</dt>
                  <dd className="font-mono text-[var(--fg)] text-right break-all">{item.doc_path}</dd>
                </div>
              )}
              {item.entity_ids && item.entity_ids.length > 0 && (
                <div className="flex items-start justify-between gap-4 pt-1 border-t border-[var(--border)]">
                  <dt className="text-[var(--fg-muted)] shrink-0 pt-0.5">{t(lang, "readerMetaEntities")}</dt>
                  <dd className="flex flex-wrap justify-end gap-1.5">
                    {item.entity_ids.map((eid) => (
                      <button
                        key={eid}
                        type="button"
                        onClick={() => onFilterEntity(eid)}
                        className="mc-pill !py-0.5 !px-2.5 text-[11px] font-mono cursor-pointer hover:border-[var(--accent)] hover:text-[var(--fg)]"
                      >
                        {eid}
                      </button>
                    ))}
                  </dd>
                </div>
              )}
            </dl>

            {/* Retrieval Score Breakdown (only when Trace / Debug is open) */}
            {debugOpen && typeof item.fused === "number" && (
              <div className="rounded-2xl bg-[var(--bg)] border border-[var(--border)] p-4 space-y-3">
                <div className="text-[11px] font-mono uppercase tracking-[0.06em] text-[var(--fg-muted)]">
                  {t(lang, "scoreLabel")}
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
                  <MeterBar label="fused" value={item.fused} />
                  <MeterBar label="vec" value={item.vec_sim ?? 0} />
                  <MeterBar label="bm25" value={item.bm25_norm ?? 0} />
                </div>
              </div>
            )}

            {/* Evolution Chain */}
            <div className="space-y-2.5 pt-4 border-t border-[var(--border)]">
              <div className="flex items-center gap-2 text-xs font-medium text-[var(--fg-secondary)]">
                <GitBranch className="w-3.5 h-3.5 text-[var(--fg-muted)]" aria-hidden="true" />
                <span>{t(lang, "evolutionChain")}</span>
              </div>
              {upstreamIds.length === 0 && downstreamIds.length === 0 ? (
                <p className="text-xs text-[var(--fg-muted)]">{t(lang, "noChain")}</p>
              ) : (
                <div className="space-y-2.5 text-xs">
                  {upstreamIds.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[var(--fg-muted)]">{t(lang, "predecessors")}</span>
                      {upstreamIds.map((id) => (
                        <button
                          key={id}
                          type="button"
                          onClick={() => onInspectId(id)}
                          className="mc-pill hover:border-[var(--accent)] hover:text-[var(--fg)] font-mono cursor-pointer"
                        >
                          {id}
                        </button>
                      ))}
                    </div>
                  )}
                  {downstreamIds.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[var(--fg-muted)]">{t(lang, "successors")}</span>
                      {downstreamIds.map((id) => (
                        <button
                          key={id}
                          type="button"
                          onClick={() => onInspectId(id)}
                          className="mc-pill hover:border-[var(--accent)] hover:text-[var(--fg)] font-mono cursor-pointer"
                        >
                          {id}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Footer Actions */}
            {item.status !== "retracted" ? (
              <div className="pt-4 border-t border-[var(--border)] flex items-center justify-end">
                <button
                  type="button"
                  className="mc-btn mc-btn-danger"
                  onClick={() => onRequestForget(item.mem_id)}
                >
                  <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{t(lang, "retractBtn")}</span>
                </button>
              </div>
            ) : restoreRecord ? (
              <div className="pt-4 border-t border-[var(--border)] flex items-center justify-end">
                <button
                  type="button"
                  className="mc-btn mc-btn-primary"
                  onClick={() => onRequestRestore(restoreRecord)}
                >
                  <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{t(lang, "restoreMemoryBtn")}</span>
                </button>
              </div>
            ) : null}
          </div>
        </aside>
      )}
    </dialog>
  );
}
