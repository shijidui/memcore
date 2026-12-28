import { memo, useEffect, useRef } from "react";
import { RotateCcw } from "lucide-react";
import { t, typeLabel } from "../i18n";
import type { Lang, MemoryItem, UndoRecord } from "../types";
import { updateSpecularPointer } from "../utils/transitions";
import { MemoryGlyph, categoryTone } from "./MemoryGlyph";

interface MemoryCardProps {
  lang: Lang;
  item: MemoryItem;
  index: number;
  isSelected: boolean;
  isMorphSource: boolean;
  isOpened: boolean;
  restoreRecord?: UndoRecord;
  onOpen: (item: MemoryItem, triggerEl: HTMLButtonElement | null) => void;
  onRequestRestore: (record: UndoRecord) => void;
}

export const MemoryCard = memo(function MemoryCard({
  lang,
  item,
  index,
  isSelected,
  isMorphSource,
  isOpened,
  restoreRecord,
  onOpen,
  onRequestRestore,
}: MemoryCardProps) {
  const cardRef = useRef<HTMLElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const el = cardRef.current;
    if (el && index < 12) {
      el.style.setProperty("--stagger", String(index));
    }
  }, [index]);

  const tone = categoryTone(item.memory_type);
  const entities = item.entity_ids ?? [];
  const visibleEntities = entities.slice(0, 3);
  const extraEntities = entities.length - visibleEntities.length;

  return (
    <article
      ref={cardRef}
      data-mem-id={item.mem_id}
      data-tone={tone}
      data-selected={isSelected ? "true" : "false"}
      data-morph-source={isMorphSource ? "true" : "false"}
      data-opened={isOpened ? "true" : "false"}
      className={`mc-gallery-card mc-memory-row ${index < 12 ? "mc-stagger-item" : ""}`}
      onPointerMove={(e) => {
        if (e.pointerType === "mouse") {
          updateSpecularPointer(cardRef.current, e.clientX, e.clientY);
        }
      }}
    >
      <div className="mc-orbit-prism-edge" aria-hidden="true" />
      <div className="mc-grid-glyph-wrap" aria-hidden="true">
        <MemoryGlyph
          memId={item.mem_id}
          memoryType={item.memory_type}
          entityCount={entities.length}
          className="w-full h-full"
        />
      </div>

      <button
        ref={triggerRef}
        type="button"
        onClick={() => onOpen(item, triggerRef.current)}
        className="relative z-10 flex-1 flex flex-col justify-between text-left p-6 gap-4 cursor-pointer focus-visible:outline-offset-[-3px]"
      >
        <div className="space-y-3 w-full min-w-0">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <span className="mc-prism-dot shrink-0" aria-hidden="true" />
              {item.memory_type && (
                <span className="text-[11px] font-mono tracking-[0.07em] uppercase text-[var(--fg-secondary)] truncate">
                  {typeLabel(lang, item.memory_type)}
                </span>
              )}
              {item.status !== "active" && (
                <span
                  className={`mc-pill !py-0 !px-2 text-[10.5px] ${
                    item.status === "retracted" ? "mc-pill-danger" : "mc-pill-warn"
                  }`}
                >
                  {item.status}
                </span>
              )}
            </div>
            <time className="text-[11px] font-mono text-[var(--fg-muted)] tabular-nums shrink-0">
              {item.doc_date}
            </time>
          </div>

          {item.body_redacted ? (
            <p className="text-[13px] italic text-[var(--fg-muted)] leading-relaxed py-2">
              {t(lang, "retractedHidden")}
            </p>
          ) : (
            <div className="space-y-2 pr-4">
              {item.title && (
                <h3 className="mc-serif text-[19px] font-medium tracking-[-0.018em] leading-[1.3] text-[var(--fg)] break-words">
                  {item.title}
                </h3>
              )}
              <p
                className={`text-[13.5px] text-[var(--fg-secondary)] leading-[1.72] break-words ${
                  item.title ? "line-clamp-3" : "line-clamp-4"
                }`}
              >
                {item.fact}
              </p>
            </div>
          )}
        </div>

        {visibleEntities.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 pt-2.5 border-t border-[var(--glass-hairline)] w-full">
            {visibleEntities.map((eid) => (
              <span key={eid} className="mc-glass-tag">
                {eid}
              </span>
            ))}
            {extraEntities > 0 && (
              <span className="text-[11px] font-mono text-[var(--fg-muted)] px-1 tabular-nums">
                +{extraEntities}
              </span>
            )}
          </div>
        )}
      </button>

      {restoreRecord && (
        <div className="relative z-10 px-6 pb-5 pt-0 flex justify-end">
          <button
            type="button"
            className="mc-btn !py-1.5 !px-3 text-xs"
            onClick={() => onRequestRestore(restoreRecord)}
          >
            <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
            <span>{t(lang, "restoreBtn")}</span>
          </button>
        </div>
      )}
    </article>
  );
});
