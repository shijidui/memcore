import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiPost } from "../api";
import { errorLabel, t } from "../i18n";
import type { ForgetPreviewData, Lang } from "../types";
import { ModalDialog } from "./Dialog";

interface ForgetDialogProps {
  memId: string | null;
  lang: Lang;
  onClose: () => void;
  onRetracted: (memId: string) => void;
}

export function ForgetDialog({ memId, lang, onClose, onRetracted }: ForgetDialogProps) {
  const [preview, setPreview] = useState<ForgetPreviewData | null>(null);
  const [reason, setReason] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [staleNotice, setStaleNotice] = useState(false);
  const [err, setErr] = useState("");

  // Request sequence & active target guards (fixes Astra report item 4: cross-target preview race)
  const previewReqSeqRef = useRef(0);
  const activeMemIdRef = useRef<string | null>(null);

  const loadPreview = useCallback(
    async (id: string) => {
      const reqId = ++previewReqSeqRef.current;
      setLoading(true);
      setErr("");
      try {
        const data = await apiPost<ForgetPreviewData>("forget/preview", { mem_id: id });
        if (reqId !== previewReqSeqRef.current || activeMemIdRef.current !== id) return;
        if (data.target.mem_id !== id) return;
        setPreview(data);
      } catch (ex) {
        if (reqId !== previewReqSeqRef.current || activeMemIdRef.current !== id) return;
        setPreview(null);
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      } finally {
        if (reqId === previewReqSeqRef.current && activeMemIdRef.current === id) {
          setLoading(false);
        }
      }
    },
    [lang]
  );

  useEffect(() => {
    // Synchronously invalidate any in-flight preview when target changes or dialog closes
    previewReqSeqRef.current += 1;
    activeMemIdRef.current = memId;
    setPreview(null);
    setReason("");
    setStaleNotice(false);
    setErr("");
    setBusy(false);

    if (memId) {
      void loadPreview(memId);
    } else {
      setLoading(false);
    }

    return () => {
      previewReqSeqRef.current += 1;
    };
  }, [memId, loadPreview]);

  async function confirmRetract() {
    if (!memId || !preview || preview.target.mem_id !== memId) return;
    const expectedId = memId;
    setBusy(true);
    setErr("");
    setStaleNotice(false);
    try {
      await apiPost("forget", {
        mem_id: expectedId,
        expected_impact_digest: preview.impact_digest,
        reason: reason.trim(),
      });
      // Dismissing the dialog cannot cancel a write already accepted by the server.
      onRetracted(expectedId);
      if (activeMemIdRef.current === expectedId) onClose();
    } catch (ex) {
      if (activeMemIdRef.current !== expectedId) return;
      if (ex instanceof ApiError && ex.code === "forget_impact_stale") {
        // Never silently retry a destructive write on 409 — reload fresh impact and require re-confirmation.
        setStaleNotice(true);
        await loadPreview(expectedId);
      } else {
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      }
    } finally {
      if (activeMemIdRef.current === expectedId) {
        setBusy(false);
      }
    }
  }

  const matchedPreview = preview && memId && preview.target.mem_id === memId ? preview : null;
  const chainCount =
    (matchedPreview?.replacement_chain.upstream.length ?? 0) +
    (matchedPreview?.replacement_chain.downstream.length ?? 0);
  const refCount =
    (matchedPreview?.possible_references.working.length ?? 0) +
    (matchedPreview?.possible_references.profile_proposals.length ?? 0);

  return (
    <ModalDialog open={Boolean(memId)} title={t(lang, "forgetTitle")} onClose={onClose}>
      <div className="space-y-4">
        <p className="text-xs text-[var(--fg-secondary)] leading-relaxed">{t(lang, "forgetNote")}</p>

        {staleNotice && (
          <div role="alert" className="rounded-xl px-3.5 py-2.5 text-xs bg-[var(--warn-soft)] text-[var(--warn)]">
            {t(lang, "forgetStaleWarn")}
          </div>
        )}

        {loading && <p className="text-xs text-[var(--fg-muted)]">Loading impact…</p>}

        {matchedPreview && !loading && (
          <div className="rounded-2xl border border-[var(--border)] bg-[var(--bg)] p-4 space-y-2.5 text-xs">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--fg-muted)]">{t(lang, "impactTarget")}</span>
              <code className="font-mono text-[var(--fg)]">{matchedPreview.target.mem_id}</code>
            </div>
            {matchedPreview.target.source_span && (
              <div className="flex items-center justify-between gap-2">
                <span className="text-[var(--fg-muted)]">source</span>
                <code className="font-mono text-[11px] text-[var(--fg-secondary)] break-all text-right">
                  {matchedPreview.target.source_span}
                </code>
              </div>
            )}
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--fg-muted)]">{t(lang, "impactChain")}</span>
              <span className="text-[var(--fg)] tabular-nums">
                {chainCount > 0 ? `${chainCount}` : t(lang, "none")}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--fg-muted)]">{t(lang, "impactSameSource")}</span>
              <span className="text-[var(--fg)] tabular-nums">
                {matchedPreview.same_source.length > 0 ? `${matchedPreview.same_source.length}` : t(lang, "none")}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[var(--fg-muted)]">{t(lang, "impactRefs")}</span>
              <span className="text-[var(--fg)] tabular-nums">
                {refCount > 0 ? `${refCount}` : t(lang, "none")}
              </span>
            </div>
            {matchedPreview.possible_references.working.length > 0 && (
              <ul className="pt-2 border-t border-[var(--border)] space-y-1 text-[var(--fg-secondary)]">
                {matchedPreview.possible_references.working.map((w) => (
                  <li key={w.item_id}>• {w.topic}</li>
                ))}
              </ul>
            )}
          </div>
        )}

        <div>
          <label className="block text-xs font-medium text-[var(--fg-secondary)] mb-1.5">
            {t(lang, "forgetReasonLabel")}
          </label>
          <input
            type="text"
            className="mc-input"
            maxLength={120}
            value={reason}
            placeholder={t(lang, "forgetReasonPh")}
            onChange={(e) => setReason(e.target.value)}
          />
        </div>

        {err && (
          <div role="alert" className="rounded-xl px-3.5 py-2.5 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
            {err}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-3 border-t border-[var(--border)]">
          {/* Destructive dialog deterministically lands initial focus on safe Cancel action */}
          <button
            type="button"
            className="mc-btn"
            autoFocus
            data-initial-focus="true"
            onClick={onClose}
            disabled={busy}
          >
            {t(lang, "cancel")}
          </button>
          <button
            type="button"
            className="mc-btn mc-btn-danger"
            onClick={() => void confirmRetract()}
            disabled={busy || loading || !matchedPreview}
          >
            {t(lang, "forgetConfirmBtn")}
          </button>
        </div>
      </div>
    </ModalDialog>
  );
}
