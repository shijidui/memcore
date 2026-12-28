import { useState } from "react";
import { AlertTriangle, Check, CheckCircle2, ChevronDown, Edit3, Lock, X } from "lucide-react";
import { ApiError, apiPost } from "../api";
import { ModalDialog } from "../components/Dialog";
import { errorLabel, t } from "../i18n";
import type { Lang, ProfileData, ProfileSection, ProposalItem, WorkingData } from "../types";

const EDITABLE_SECTIONS = [1, 3, 4, 5, 6, 7] as const;

interface ProfilePageProps {
  lang: Lang;
  profile: ProfileData | null;
  working: WorkingData | null;
  onRefresh: () => Promise<ProfileData | null>;
  onNotice: (msg: string) => void;
}

function hasForbiddenHeading(text: string): boolean {
  if (/[\x00\x0b\x0c\x1c-\x1e\x85\u2028\u2029]/.test(text)) return true;
  return text
    .replace(/\r\n/g, "\n")
    .split("\n")
    .some((line) => /^#{1,2}(?:\s|$)/.test(line.trimStart()) || line.trim() === "---");
}

function renderSafeBody(body: string, emptyText: string) {
  if (!body.trim()) {
    return <p className="text-xs italic text-[var(--fg-muted)]">{emptyText}</p>;
  }
  const lines = body.split("\n").filter((l) => l.trim().length > 0);
  return (
    <ul className="space-y-2.5 text-[14px] text-[var(--fg-secondary)] leading-[1.78]">
      {lines.map((line, i) => {
        const isBullet = /^[-*]\s+/.test(line.trim());
        const clean = isBullet ? line.trim().replace(/^[-*]\s+/, "") : line;
        return (
          <li key={i} className={isBullet ? "flex items-start gap-3" : ""}>
            {isBullet && (
              <span
                className="w-1.5 h-1.5 rounded-full bg-[var(--accent)] mt-[10px] shrink-0 opacity-75"
                aria-hidden="true"
              />
            )}
            <span className="break-words">{clean}</span>
          </li>
        );
      })}
    </ul>
  );
}

export function ProfilePage({ lang, profile, working, onRefresh, onNotice }: ProfilePageProps) {
  const [propSections, setPropSections] = useState<Record<string, number>>({});
  const [propCustom, setPropCustom] = useState<Record<string, string>>({});
  const [rejectTarget, setRejectTarget] = useState<ProposalItem | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [busyProp, setBusyProp] = useState("");
  const [workingOpen, setWorkingOpen] = useState(false);

  // Inline chapter editor with pinned baseSha for safe 409 conflict recovery
  const [editingSec, setEditingSec] = useState<number | null>(null);
  const [editBaseSha, setEditBaseSha] = useState("");
  const [draftBody, setDraftBody] = useState("");
  const [draftInvalid, setDraftInvalid] = useState(false);
  const [savingSec, setSavingSec] = useState(false);
  const [conflictLatest, setConflictLatest] = useState<{ sha: string; body: string } | null>(null);
  const [err, setErr] = useState("");

  function startEdit(sec: ProfileSection) {
    setEditingSec(sec.section);
    setEditBaseSha(profile?.profile_sha256 ?? "");
    setDraftBody(sec.body);
    setDraftInvalid(false);
    setConflictLatest(null);
    setErr("");
  }

  async function saveSection(secNum: number, expectedSha: string) {
    if (hasForbiddenHeading(draftBody)) {
      setDraftInvalid(true);
      setErr(t(lang, "sectionEditHint"));
      return;
    }
    setSavingSec(true);
    setErr("");
    try {
      await apiPost("profile/section", {
        section: secNum,
        body: draftBody,
        expected_profile_sha256: expectedSha,
      });
      setEditingSec(null);
      setConflictLatest(null);
      await onRefresh();
      onNotice(t(lang, "sectionSaved"));
    } catch (ex) {
      if (ex instanceof ApiError && ex.code === "profile_version_conflict") {
        const latest = await onRefresh();
        const latestSec = latest?.sections.find((s) => s.section === secNum);
        setConflictLatest({
          sha: latest?.profile_sha256 ?? "",
          body: latestSec?.body ?? "",
        });
      } else {
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      }
    } finally {
      setSavingSec(false);
    }
  }

  async function approveProposal(p: ProposalItem) {
    if (!profile) return;
    setBusyProp(p.proposal_id);
    setErr("");
    try {
      const targetSec = propSections[p.proposal_id] ?? 3;
      const custom = (propCustom[p.proposal_id] ?? "").trim();
      const body: Record<string, unknown> = {
        proposal_id: p.proposal_id,
        expected_profile_sha256: profile.profile_sha256,
        section: targetSec,
      };
      if (custom) body.custom_text = custom;
      await apiPost("proposals/approve", body);
      await onRefresh();
      onNotice(t(lang, "proposalApproved"));
    } catch (ex) {
      setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      if (ex instanceof ApiError && ex.code === "profile_version_conflict") {
        await onRefresh();
      }
    } finally {
      setBusyProp("");
    }
  }

  async function confirmReject() {
    if (!profile || !rejectTarget) return;
    setBusyProp(rejectTarget.proposal_id);
    setErr("");
    try {
      await apiPost("proposals/reject", {
        proposal_id: rejectTarget.proposal_id,
        expected_profile_sha256: profile.profile_sha256,
        reason: rejectReason.trim(),
      });
      setRejectTarget(null);
      setRejectReason("");
      await onRefresh();
      onNotice(t(lang, "proposalRejected"));
    } catch (ex) {
      setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
    } finally {
      setBusyProp("");
    }
  }

  const proposals = profile?.proposals ?? [];
  const sections = profile?.sections ?? [];

  return (
    <div className="max-w-[980px] mx-auto px-5 sm:px-8 pt-8 pb-28 space-y-10">
      {/* Editorial Monograph Masthead */}
      <header className="space-y-4 border-b border-[var(--border)] pb-8">
        <div className="mc-eyebrow">{t(lang, "profileEyebrow")}</div>
        <div className="flex flex-col md:flex-row md:items-end justify-between gap-4">
          <div className="space-y-2 max-w-xl">
            <h1 className="mc-editorial-hero text-[36px] sm:text-[46px]">
              {t(lang, "profileTitle")}
            </h1>
            <p className="text-[14px] text-[var(--fg-secondary)] leading-relaxed">
              {t(lang, "profileSubtitle")}
            </p>
          </div>
          {sections.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {sections.map((sec) => (
                <a
                  key={sec.section}
                  href={`#profile-sec-${sec.section}`}
                  className="mc-pill !py-1 !px-2.5 text-[11.5px] font-mono hover:border-[var(--border-strong)] hover:text-[var(--fg)]"
                >
                  §{sec.section}
                </a>
              ))}
            </div>
          )}
        </div>
      </header>

      {err && (
        <div role="alert" className="rounded-2xl px-4 py-3 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
          {err}
        </div>
      )}

      {/* Pending Proposals Adjudication Ribbon */}
      {proposals.length === 0 ? (
        <div className="flex items-center justify-between gap-3 px-4 py-3 rounded-2xl bg-[var(--bg-subtle)] border border-[var(--border)] text-xs text-[var(--fg-secondary)]">
          <span className="inline-flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 text-[var(--ok)] shrink-0" aria-hidden="true" />
            <span>{t(lang, "noProposals")}</span>
          </span>
          <span className="font-mono text-[11px] text-[var(--fg-muted)] tabular-nums">§9 · 0</span>
        </div>
      ) : (
        <section className="mc-card border-[var(--accent-border)] overflow-hidden">
          <div className="px-6 py-3.5 border-b border-[var(--border)] flex items-center justify-between gap-2 bg-[var(--bg-subtle)]">
            <h2 className="text-xs font-mono uppercase tracking-[0.06em] text-[var(--accent)] font-semibold">
              {t(lang, "pendingProposalsTitle")}
            </h2>
            <span className="mc-pill mc-pill-accent tabular-nums">{profile?.pending_count ?? proposals.length}</span>
          </div>
          <div className="divide-y divide-[var(--border)]">
            {proposals.map((p) => {
              const secVal = propSections[p.proposal_id] ?? 3;
              const isBusy = busyProp === p.proposal_id;
              return (
                <div key={p.proposal_id} className="p-6 space-y-4">
                  <div className="space-y-1.5">
                    <div className="mc-serif text-[18px] font-medium text-[var(--fg)] leading-snug">
                      {p.content}
                    </div>
                    {p.evidence && <p className="text-xs text-[var(--fg-secondary)] leading-relaxed">{p.evidence}</p>}
                    {p.rationale && <p className="text-xs text-[var(--fg-muted)]">{p.rationale}</p>}
                    {p.risk && <span className="mc-pill mc-pill-warn">{p.risk}</span>}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <select
                      className="mc-input !w-auto !py-1.5 text-xs"
                      aria-label={t(lang, "targetSection")}
                      value={secVal}
                      onChange={(e) =>
                        setPropSections((prev) => ({ ...prev, [p.proposal_id]: Number(e.target.value) }))
                      }
                    >
                      {EDITABLE_SECTIONS.map((n) => (
                        <option key={n} value={n}>
                          §{n}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      className="mc-input !w-auto flex-1 min-w-[200px] !py-1.5 text-xs"
                      placeholder={t(lang, "customTextPh")}
                      value={propCustom[p.proposal_id] ?? ""}
                      onChange={(e) =>
                        setPropCustom((prev) => ({ ...prev, [p.proposal_id]: e.target.value }))
                      }
                    />
                    <button
                      type="button"
                      className="mc-btn mc-btn-primary"
                      disabled={isBusy}
                      onClick={() => void approveProposal(p)}
                    >
                      <Check className="w-3.5 h-3.5" aria-hidden="true" />
                      {t(lang, "approveBtn")}
                    </button>
                    <button
                      type="button"
                      className="mc-btn"
                      disabled={isBusy}
                      onClick={() => {
                        setRejectTarget(p);
                        setRejectReason("");
                      }}
                    >
                      <X className="w-3.5 h-3.5" aria-hidden="true" />
                      {t(lang, "rejectBtn")}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        </section>
      )}

      {/* Active Horizon (working.md) */}
      <section className="space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-baseline gap-2.5">
            <h2 className="mc-serif text-[22px] font-medium text-[var(--fg)]">
              {t(lang, "workingFocus")}
            </h2>
            <span className="text-xs font-mono text-[var(--fg-muted)] tabular-nums">
              {working?.items.length ?? 0}
            </span>
          </div>
          {working?.text && (
            <button
              type="button"
              className="mc-btn mc-btn-ghost !py-1.5 text-xs"
              aria-expanded={workingOpen}
              onClick={() => setWorkingOpen((v) => !v)}
            >
              <span>{t(lang, "fullWorkingDoc")}</span>
              <ChevronDown
                className={`w-3.5 h-3.5 transition-transform duration-200 ${workingOpen ? "rotate-180" : ""}`}
                aria-hidden="true"
              />
            </button>
          )}
        </div>

        {working && working.items.length > 0 ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
            {working.items.map((w) => (
              <div key={w.item_id} className="mc-card p-4 space-y-1.5">
                <div className="text-[11px] font-mono uppercase tracking-[0.05em] text-[var(--fg-muted)]">
                  {w.section}
                </div>
                <div className="text-[13.5px] font-medium text-[var(--fg)] leading-snug">{w.topic}</div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-[var(--fg-muted)]">{t(lang, "noWorkingTopics")}</p>
        )}

        {working?.text && (
          <div
            className="mc-collapse"
            data-open={workingOpen ? "true" : "false"}
            aria-hidden={!workingOpen}
            inert={!workingOpen}
          >
            <div className="mc-collapse-inner">
              <pre className="mc-card p-6 text-xs whitespace-pre-wrap break-words text-[var(--fg-secondary)] font-sans leading-[1.78]">
                {working.text}
              </pre>
            </div>
          </div>
        )}
      </section>

      {/* §1 - §7 Monograph Chapters */}
      <section className="grid grid-cols-1 md:grid-cols-2 gap-5">
        {sections.map((sec) => {
          const isEditing = editingSec === sec.section;
          const chapterNum = String(sec.section).padStart(2, "0");
          return (
            <article
              key={sec.section}
              id={`profile-sec-${sec.section}`}
              className={`mc-card p-7 space-y-4 ${isEditing ? "md:col-span-2 border-[var(--accent)]" : ""}`}
            >
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-baseline gap-3.5 min-w-0">
                  <span className="mc-numeral text-[28px] shrink-0">{chapterNum}</span>
                  <div className="min-w-0 space-y-0.5">
                    <h3 className="mc-serif text-[20px] font-medium text-[var(--fg)] leading-snug">
                      {sec.title}
                    </h3>
                    {sec.verified_at && (
                      <div className="text-[11px] font-mono text-[var(--fg-muted)] tabular-nums">
                        {t(lang, "verifiedAt")} {sec.verified_at}
                      </div>
                    )}
                  </div>
                </div>

                {!sec.editable ? (
                  <span className="mc-pill text-[11px] shrink-0">
                    <Lock className="w-3 h-3" aria-hidden="true" />
                    {t(lang, "readOnlySection")}
                  </span>
                ) : !isEditing ? (
                  <button
                    type="button"
                    className="mc-btn mc-btn-ghost !py-1 !px-2.5 text-xs shrink-0"
                    onClick={() => startEdit(sec)}
                  >
                    <Edit3 className="w-3.5 h-3.5" aria-hidden="true" />
                    {t(lang, "edit")}
                  </button>
                ) : null}
              </div>

              {isEditing ? (
                <div className="space-y-4 pt-2 border-t border-[var(--border)]">
                  <p className="text-xs text-[var(--fg-muted)]">{t(lang, "sectionEditHint")}</p>
                  <textarea
                    className="mc-input min-h-[160px] font-mono text-xs leading-relaxed resize-y"
                    value={draftBody}
                    aria-invalid={draftInvalid ? "true" : "false"}
                    onChange={(e) => {
                      setDraftBody(e.target.value);
                      setDraftInvalid(hasForbiddenHeading(e.target.value));
                    }}
                  />

                  {conflictLatest && (
                    <div role="alert" className="rounded-2xl bg-[var(--warn-soft)] p-4 space-y-3">
                      <div className="flex items-start gap-2 text-xs text-[var(--warn)]">
                        <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
                        <div>
                          <div className="font-semibold">{t(lang, "conflictTitle")}</div>
                          <p className="mt-0.5">{t(lang, "conflictDesc")}</p>
                        </div>
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                        <div className="rounded-xl bg-[var(--bg-card)] border border-[var(--border)] p-3.5">
                          <div className="font-semibold text-[var(--fg)] mb-1.5">{t(lang, "yourDraft")}</div>
                          <pre className="whitespace-pre-wrap break-words font-mono text-[11px] text-[var(--fg-secondary)]">
                            {draftBody || "—"}
                          </pre>
                        </div>
                        <div className="rounded-xl bg-[var(--bg-card)] border border-[var(--border)] p-3.5">
                          <div className="font-semibold text-[var(--fg)] mb-1.5">{t(lang, "latestSaved")}</div>
                          <pre className="whitespace-pre-wrap break-words font-mono text-[11px] text-[var(--fg-secondary)]">
                            {conflictLatest.body || "—"}
                          </pre>
                        </div>
                      </div>
                      <div className="flex flex-wrap gap-2 justify-end">
                        <button
                          type="button"
                          className="mc-btn"
                          onClick={() => {
                            setEditingSec(null);
                            setConflictLatest(null);
                          }}
                        >
                          {t(lang, "discardDraft")}
                        </button>
                        <button
                          type="button"
                          className="mc-btn mc-btn-primary"
                          disabled={savingSec || !conflictLatest.sha}
                          onClick={() => void saveSection(sec.section, conflictLatest.sha)}
                        >
                          {t(lang, "overwriteLatest")}
                        </button>
                      </div>
                    </div>
                  )}

                  {!conflictLatest && (
                    <div className="flex items-center justify-end gap-2">
                      <button
                        type="button"
                        className="mc-btn"
                        disabled={savingSec}
                        onClick={() => {
                          setEditingSec(null);
                          setErr("");
                        }}
                      >
                        {t(lang, "cancel")}
                      </button>
                      <button
                        type="button"
                        className="mc-btn mc-btn-primary"
                        disabled={savingSec || draftInvalid || !editBaseSha}
                        onClick={() => editBaseSha && void saveSection(sec.section, editBaseSha)}
                      >
                        {t(lang, "save")}
                      </button>
                    </div>
                  )}
                </div>
              ) : (
                <div className="pt-1 border-t border-[var(--border)]">
                  <div className="pt-3">{renderSafeBody(sec.body, t(lang, "emptySection"))}</div>
                </div>
              )}
            </article>
          );
        })}
      </section>

      {/* Reject Proposal Confirmation Dialog */}
      <ModalDialog
        open={Boolean(rejectTarget)}
        title={t(lang, "rejectTitle")}
        onClose={() => setRejectTarget(null)}
      >
        <div className="space-y-4">
          {rejectTarget && (
            <p className="text-xs text-[var(--fg-secondary)] bg-[var(--bg)] border border-[var(--border)] rounded-xl p-3.5">
              {rejectTarget.content}
            </p>
          )}
          <input
            type="text"
            className="mc-input"
            placeholder={t(lang, "rejectReasonPh")}
            value={rejectReason}
            onChange={(e) => setRejectReason(e.target.value)}
          />
          <div className="flex justify-end gap-2 pt-3 border-t border-[var(--border)]">
            <button
              type="button"
              className="mc-btn"
              autoFocus
              data-initial-focus="true"
              onClick={() => setRejectTarget(null)}
            >
              {t(lang, "cancel")}
            </button>
            <button
              type="button"
              className="mc-btn mc-btn-danger"
              disabled={Boolean(busyProp)}
              onClick={() => void confirmReject()}
            >
              {t(lang, "rejectBtn")}
            </button>
          </div>
        </div>
      </ModalDialog>
    </div>
  );
}
