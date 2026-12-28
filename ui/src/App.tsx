import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, Clock, RotateCcw, X } from "lucide-react";
import { ApiError, apiPost, bootstrapSession, clearSessionToken } from "./api";
import { CreateMemoryDialog } from "./components/CreateMemoryDialog";
import { ModalDialog } from "./components/Dialog";
import { ForgetDialog } from "./components/ForgetDialog";
import { TopNav } from "./components/TopNav";
import { errorLabel, loadInitialLang, saveLang, t } from "./i18n";
import { MemoriesPage } from "./pages/MemoriesPage";
import { ProfilePage } from "./pages/ProfilePage";
import { SettingsPage } from "./pages/SettingsPage";
import { applyTheme, loadTheme, subscribeThemeStorage } from "./theme";
import type {
  HealthData,
  Lang,
  NavTab,
  OverviewData,
  ProfileData,
  ThemeMode,
  UndoRecord,
  WorkingData,
} from "./types";

function formatIdle(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

export function App() {
  const [lang, setLang] = useState<Lang>(loadInitialLang);
  const [theme, setTheme] = useState<ThemeMode>(loadTheme);
  const [authState, setAuthState] = useState<"connecting" | "ready" | "failed" | "stopped">("connecting");
  const [tab, setTab] = useState<NavTab>("memories");

  const [health, setHealth] = useState<HealthData | null>(null);
  const [overview, setOverview] = useState<OverviewData | null>(null);
  const [profile, setProfile] = useState<ProfileData | null>(null);
  const [working, setWorking] = useState<WorkingData | null>(null);
  const [undoList, setUndoList] = useState<UndoRecord[]>([]);

  const [notice, setNotice] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [createInitialFact, setCreateInitialFact] = useState("");
  const [focusMemId, setFocusMemId] = useState<string | null>(null);
  const [forgetMemId, setForgetMemId] = useState<string | null>(null);
  const [restoreTarget, setRestoreTarget] = useState<UndoRecord | null>(null);
  const [busyUndo, setBusyUndo] = useState(false);
  const [undoErr, setUndoErr] = useState("");
  const [exitOpen, setExitOpen] = useState(false);
  const [reloadSeq, setReloadSeq] = useState(0);
  const [retractedMemId, setRetractedMemId] = useState<string | null>(null);
  const [restoredMemId, setRestoredMemId] = useState<string | null>(null);
  const [searchFocusSeq, setSearchFocusSeq] = useState(0);

  const showNotice = useCallback((msg: string) => {
    setNotice(msg);
  }, []);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 4600);
    return () => window.clearTimeout(timer);
  }, [notice]);

  useEffect(() => {
    saveLang(lang);
  }, [lang]);

  useEffect(() => {
    applyTheme(theme, false);
    return subscribeThemeStorage(setTheme);
  }, [theme]);

  // Global Cmd/Ctrl + K focuses Memories search
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (document.querySelector("dialog.mc-dialog[open]")) return;
        setTab("memories");
        setSearchFocusSeq((n) => n + 1);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const loadProfile = useCallback(async (): Promise<ProfileData | null> => {
    try {
      const p = await apiPost<ProfileData>("profile");
      setProfile(p);
      return p;
    } catch (ex) {
      if (ex instanceof ApiError && ex.status === 403) setAuthState("failed");
      return null;
    }
  }, []);

  const loadAll = useCallback(async (poll = false) => {
    setRefreshing(true);
    try {
      const opts = poll ? { poll: true } : undefined;
      const [h, ov, p, w, u] = await Promise.all([
        apiPost<HealthData>("health", {}, opts),
        apiPost<OverviewData>("overview", {}, opts),
        apiPost<ProfileData>("profile", {}, opts),
        apiPost<WorkingData>("working", {}, opts),
        apiPost<{ items: UndoRecord[] }>("undo/list", {}, opts),
      ]);
      setHealth(h);
      setOverview(ov);
      setProfile(p);
      setWorking(w);
      setUndoList(u.items);
      setReloadSeq((n) => n + 1);
    } catch (ex) {
      if (ex instanceof ApiError && ex.status === 403) {
        setAuthState("failed");
      }
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    void (async () => {
      const ok = await bootstrapSession();
      if (!active) return;
      if (!ok) {
        setAuthState("failed");
        return;
      }
      setAuthState("ready");
      await loadAll(false);
    })();
    return () => {
      active = false;
    };
  }, [loadAll]);

  // Background health poll (X-MemCore-Poll: 1 never resets idle timeout)
  useEffect(() => {
    if (authState !== "ready") return;
    const timer = window.setInterval(async () => {
      try {
        const h = await apiPost<HealthData>("health", {}, { poll: true });
        setHealth(h);
      } catch (ex) {
        if (ex instanceof ApiError && ex.status === 403) {
          setAuthState("failed");
        }
      }
    }, 20000);
    return () => window.clearInterval(timer);
  }, [authState]);

  async function keepSessionAlive() {
    await loadProfile();
    const h = await apiPost<HealthData>("health", {}, { poll: true });
    setHealth(h);
  }

  async function retryGitBackup() {
    try {
      await apiPost("git/retry");
      await loadAll(false);
      showNotice(t(lang, "gitRetriedOk"));
    } catch (ex) {
      showNotice(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
    }
  }

  async function confirmExit() {
    try {
      await apiPost("shutdown");
    } catch {
      // Ignore shutdown disconnect
    }
    clearSessionToken();
    setExitOpen(false);
    setAuthState("stopped");
  }

  async function confirmRestore() {
    if (!restoreTarget) return;
    setBusyUndo(true);
    setUndoErr("");
    try {
      const res = await apiPost<{ already_undone?: boolean }>("undo", { tx_id: restoreTarget.tx_id });
      const restoredId = restoreTarget.mem_id;
      setRestoreTarget(null);
      setRestoredMemId(restoredId);
      setFocusMemId(restoredId);
      await loadAll(false);
      showNotice(t(lang, res.already_undone ? "restoreAlreadyDone" : "restoreDone"));
    } catch (ex) {
      setUndoErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
    } finally {
      setBusyUndo(false);
    }
  }

  function openCreateModal(initialFact = "") {
    setCreateInitialFact(initialFact);
    setCreateOpen(true);
  }

  function handleCreatedMemory(memId: string, replayed: boolean) {
    setFocusMemId(memId);
    setTab("memories");
    void loadAll(false);
    showNotice(t(lang, replayed ? "memoryReplayed" : "memorySaved"));
  }

  function handleThemeSelect(next: ThemeMode) {
    setTheme(next);
    applyTheme(next, true);
  }

  if (authState === "connecting") {
    return (
      <main className="min-h-screen flex items-center justify-center p-6">
        <div className="text-center space-y-2.5">
          <div className="mc-serif text-xl text-[var(--fg)]">{t(lang, "appName")}</div>
          <p className="text-xs text-[var(--fg-muted)]">{t(lang, "connecting")}</p>
        </div>
      </main>
    );
  }

  if (authState === "failed" || authState === "stopped") {
    return (
      <main className="min-h-screen flex items-center justify-center p-6">
        <div className="mc-card max-w-md w-full p-8 space-y-3 text-center mc-view-enter">
          <div className="mc-serif text-[22px] font-medium text-[var(--fg)]">{t(lang, "appName")}</div>
          <p className="text-xs text-[var(--fg-secondary)] leading-relaxed">{t(lang, "authFailed")}</p>
        </div>
      </main>
    );
  }

  const idleExpiring = health !== null && health.idle_seconds > 0 && health.idle_seconds <= 120;
  const gitPending = Boolean(health?.pending_git_tx || overview?.pending_git_tx || overview?.sync_pending);
  const pendingProposals = overview?.pending_proposals ?? profile?.pending_count ?? 0;
  const failCount = overview?.counts.FAIL ?? 0;

  return (
    <div className="min-h-screen flex flex-col">
      <TopNav
        lang={lang}
        theme={theme}
        tab={tab}
        health={health}
        pendingProposals={pendingProposals}
        failCount={failCount}
        refreshing={refreshing}
        onSelectTab={(next) => {
          setTab(next);
          window.scrollTo({ top: 0, behavior: "smooth" });
        }}
        onOpenCreate={() => openCreateModal("")}
        onToggleLang={() => setLang((prev) => (prev === "en" ? "zh" : "en"))}
        onSelectTheme={handleThemeSelect}
        onRefresh={() => void loadAll(false)}
        onRequestExit={() => setExitOpen(true)}
      />

      <main className="flex-1 min-w-0 w-full">
        {(idleExpiring || gitPending) && (
          <div className="relative z-25 max-w-[980px] mx-auto px-5 sm:px-8 pt-3 space-y-2.5">
            {idleExpiring && (
              <div
                role="status"
                className="mc-card px-4 py-3 border-[var(--warn)] bg-[var(--warn-soft)] text-[var(--warn)] text-xs flex flex-wrap items-center justify-between gap-2 mc-view-enter"
              >
                <span className="inline-flex items-center gap-2">
                  <Clock className="w-4 h-4 shrink-0" aria-hidden="true" />
                  {t(lang, "sessionExpiring")} ({formatIdle(health.idle_seconds)})
                </span>
                <button type="button" className="mc-btn !py-1 text-xs" onClick={() => void keepSessionAlive()}>
                  {t(lang, "keepAlive")}
                </button>
              </div>
            )}

            {gitPending && (
              <div
                role="alert"
                className="mc-card px-4 py-3 border-[var(--warn)] bg-[var(--warn-soft)] text-[var(--warn)] text-xs flex flex-wrap items-center justify-between gap-2 mc-view-enter"
              >
                <span className="inline-flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
                  {t(lang, "gitPendingBanner")}
                </span>
                <button type="button" className="mc-btn !py-1 text-xs" onClick={() => void retryGitBackup()}>
                  {t(lang, "retryGit")}
                </button>
              </div>
            )}
          </div>
        )}

        <div key={tab} className="mc-view-enter">
          {tab === "memories" && (
            <MemoriesPage
              lang={lang}
              health={health}
              overview={overview}
              working={working}
              undoList={undoList}
              focusMemId={focusMemId}
              retractedMemId={retractedMemId}
              restoredMemId={restoredMemId}
              reloadSeq={reloadSeq}
              searchFocusSeq={searchFocusSeq}
              onClearFocus={() => setFocusMemId(null)}
              onClearRetracted={() => setRetractedMemId(null)}
              onClearRestored={() => setRestoredMemId(null)}
              onNavigate={setTab}
              onOpenCreate={openCreateModal}
              onMemoryCreated={handleCreatedMemory}
              onRequestForget={(id) => setForgetMemId(id)}
              onRequestRestore={(rec) => {
                setUndoErr("");
                setRestoreTarget(rec);
              }}
            />
          )}

          {tab === "profile" && (
            <ProfilePage
              lang={lang}
              profile={profile}
              working={working}
              onRefresh={loadProfile}
              onNotice={showNotice}
            />
          )}

          {tab === "settings" && (
            <SettingsPage
              lang={lang}
              health={health}
              overview={overview}
              undoList={undoList}
              onRequestRestore={(rec) => {
                setUndoErr("");
                setRestoreTarget(rec);
              }}
            />
          )}
        </div>
      </main>

      {/* Soft Glass Toast */}
      <div role="status" aria-live="polite" className={notice ? "mc-toast" : "sr-only"}>
        {notice && (
          <>
            <span className="w-2 h-2 rounded-full bg-[var(--accent)] shrink-0" aria-hidden="true" />
            <span className="flex-1 text-[var(--fg)]">{notice}</span>
            <button
              type="button"
              className="mc-btn mc-btn-ghost !p-1"
              aria-label={t(lang, "close")}
              onClick={() => setNotice("")}
            >
              <X className="w-3.5 h-3.5" aria-hidden="true" />
            </button>
          </>
        )}
      </div>

      {/* Modals */}
      <CreateMemoryDialog
        open={createOpen}
        lang={lang}
        initialFact={createInitialFact}
        onClose={() => setCreateOpen(false)}
        onCreated={handleCreatedMemory}
      />

      <ForgetDialog
        memId={forgetMemId}
        lang={lang}
        onClose={() => setForgetMemId(null)}
        onRetracted={(id) => {
          setRetractedMemId(id);
          void loadAll(false);
          showNotice(t(lang, "forgetDone"));
        }}
      />

      <ModalDialog
        open={Boolean(restoreTarget)}
        title={t(lang, "restoreConfirmTitle")}
        onClose={() => setRestoreTarget(null)}
      >
        <div className="space-y-4">
          <p className="text-xs text-[var(--fg-secondary)] leading-relaxed">{t(lang, "restoreConfirmBody")}</p>
          {restoreTarget && (
            <div className="rounded-2xl bg-[var(--bg)] border border-[var(--border)] p-4 text-xs font-mono space-y-1">
              <div className="text-[var(--fg)]">{restoreTarget.mem_id}</div>
              <div className="text-[var(--fg-muted)]">
                {restoreTarget.doc_path} · {restoreTarget.ts}
              </div>
            </div>
          )}
          {undoErr && (
            <div role="alert" className="rounded-xl px-3.5 py-2.5 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
              {undoErr}
            </div>
          )}
          <div className="flex justify-end gap-2 pt-3 border-t border-[var(--border)]">
            <button
              type="button"
              className="mc-btn"
              autoFocus
              data-initial-focus="true"
              disabled={busyUndo}
              onClick={() => setRestoreTarget(null)}
            >
              {t(lang, "cancel")}
            </button>
            <button
              type="button"
              className="mc-btn mc-btn-primary"
              disabled={busyUndo}
              onClick={() => void confirmRestore()}
            >
              <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
              {t(lang, "restoreBtn")}
            </button>
          </div>
        </div>
      </ModalDialog>

      <ModalDialog open={exitOpen} title={t(lang, "exitConfirmTitle")} onClose={() => setExitOpen(false)}>
        <div className="space-y-4">
          <p className="text-xs text-[var(--fg-secondary)] leading-relaxed">{t(lang, "exitConfirmBody")}</p>
          <div className="flex justify-end gap-2 pt-3 border-t border-[var(--border)]">
            <button
              type="button"
              className="mc-btn"
              autoFocus
              data-initial-focus="true"
              onClick={() => setExitOpen(false)}
            >
              {t(lang, "cancel")}
            </button>
            <button type="button" className="mc-btn mc-btn-danger" onClick={() => void confirmExit()}>
              {t(lang, "exit")}
            </button>
          </div>
        </div>
      </ModalDialog>
    </div>
  );
}
