import { type FormEvent, useEffect, useId, useState } from "react";
import { ApiError, apiPost } from "../api";
import { errorLabel, t, typeLabel } from "../i18n";
import type { Lang } from "../types";
import { ModalDialog } from "./Dialog";

const MEMORY_TYPES = [
  "fact",
  "preference",
  "project_decision",
  "hard_constraint",
  "milestone",
  "emotional_pulse",
  "lifestyle",
] as const;

interface CreateMemoryDialogProps {
  open: boolean;
  lang: Lang;
  initialFact?: string;
  onClose: () => void;
  onCreated: (memId: string, replayed: boolean) => void;
}

function makeKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `k-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export function CreateMemoryDialog({
  open,
  lang,
  initialFact = "",
  onClose,
  onCreated,
}: CreateMemoryDialogProps) {
  const [title, setTitle] = useState("");
  const [fact, setFact] = useState(initialFact);
  const [memoryType, setMemoryType] = useState<string>("fact");
  const [section, setSection] = useState<"样本" | "观察中">("样本");
  const [entitiesText, setEntitiesText] = useState("");
  const [idemKey, setIdemKey] = useState(makeKey);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [factInvalid, setFactInvalid] = useState(false);

  const factHintId = useId();
  const factErrId = useId();

  useEffect(() => {
    if (open) {
      setTitle("");
      setFact(initialFact);
      setMemoryType("fact");
      setSection("样本");
      setEntitiesText("");
      setIdemKey(makeKey());
      setErr("");
      setFactInvalid(false);
    }
  }, [open, initialFact]);

  async function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!fact.trim()) {
      setFactInvalid(true);
      return;
    }
    setBusy(true);
    setErr("");
    try {
      const entityIds = entitiesText
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await apiPost<{
        ok: boolean;
        mem_id: string;
        idempotent_replay?: boolean;
      }>("memories/create", {
        fact: fact.trim(),
        title: title.trim(),
        memory_type: memoryType,
        section,
        entity_ids: entityIds,
        idempotency_key: idemKey,
      });
      onCreated(res.mem_id, Boolean(res.idempotent_replay));
      onClose();
    } catch (ex) {
      const code = ex instanceof ApiError ? ex.code : "operation_failed";
      setErr(errorLabel(lang, code));
    } finally {
      setBusy(false);
    }
  }

  return (
    <ModalDialog open={open} title={t(lang, "createTitle")} onClose={onClose}>
      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1.5">
            {t(lang, "fieldTitle")}
          </label>
          <input
            type="text"
            className="mc-input"
            maxLength={160}
            value={title}
            placeholder={t(lang, "fieldTitlePh")}
            onChange={(e) => {
              setTitle(e.target.value);
              setIdemKey(makeKey());
            }}
          />
        </div>

        <div>
          <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1">
            {t(lang, "fieldFact")}
          </label>
          <p id={factHintId} className="text-xs text-[var(--fg-muted)] mb-1.5">
            {t(lang, "fieldFactHint")}
          </p>
          <textarea
            className="mc-input min-h-[112px] resize-y"
            required
            data-initial-focus="true"
            maxLength={2000}
            value={fact}
            placeholder={t(lang, "fieldFactPh")}
            aria-invalid={factInvalid ? "true" : "false"}
            aria-describedby={factInvalid ? `${factHintId} ${factErrId}` : factHintId}
            onBlur={(e) => setFactInvalid(!e.currentTarget.validity.valid || !fact.trim())}
            onChange={(e) => {
              setFact(e.target.value);
              setIdemKey(makeKey());
              if (factInvalid && e.target.value.trim()) setFactInvalid(false);
            }}
          />
          {factInvalid && (
            <p id={factErrId} className="mt-1 text-xs text-[var(--danger)]">
              {t(lang, "fieldFactRequired")}
            </p>
          )}
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1.5">
              {t(lang, "fieldType")}
            </label>
            <select
              className="mc-input"
              value={memoryType}
              onChange={(e) => {
                setMemoryType(e.target.value);
                setIdemKey(makeKey());
              }}
            >
              {MEMORY_TYPES.map((mt) => (
                <option key={mt} value={mt}>
                  {typeLabel(lang, mt)}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1.5">
              {t(lang, "fieldSection")}
            </label>
            <select
              className="mc-input"
              value={section}
              onChange={(e) => {
                setSection(e.target.value as "样本" | "观察中");
                setIdemKey(makeKey());
              }}
            >
              <option value="样本">{t(lang, "sectionSample")}</option>
              <option value="观察中">{t(lang, "sectionObserve")}</option>
            </select>
          </div>
        </div>

        <div>
          <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1.5">
            {t(lang, "fieldEntities")}
          </label>
          <input
            type="text"
            className="mc-input"
            value={entitiesText}
            placeholder={t(lang, "fieldEntitiesPh")}
            onChange={(e) => {
              setEntitiesText(e.target.value);
              setIdemKey(makeKey());
            }}
          />
        </div>

        {err && (
          <div role="alert" className="rounded-xl px-3.5 py-2.5 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
            {err}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-3 border-t border-[var(--border)]">
          <button type="button" className="mc-btn" onClick={onClose} disabled={busy}>
            {t(lang, "cancel")}
          </button>
          <button type="submit" className="mc-btn mc-btn-primary" disabled={busy}>
            {t(lang, "save")}
          </button>
        </div>
      </form>
    </ModalDialog>
  );
}
