import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Calendar,
  Info,
  LayoutGrid,
  ListFilter,
  Orbit,
  Pause,
  Play,
  Plus,
  Sparkles,
  X,
} from "lucide-react";
import { ApiError, apiPost } from "../api";
import { CommandCapsule, type CommandMode } from "../components/CommandCapsule";
import { MemoryCard } from "../components/MemoryCard";
import { MemoryConstellation } from "../components/MemoryConstellation";
import { type PrismTone } from "../components/MemoryGlyph";
import { MemoryReaderModal } from "../components/MemoryReaderModal";
import { MemoryRingCarousel } from "../components/MemoryRingCarousel";
import { errorLabel, t, typeLabel } from "../i18n";
import type {
  BrowseData,
  HealthData,
  Lang,
  MemoryItem,
  NavTab,
  OverviewData,
  SearchData,
  SearchMode,
  TimelineData,
  UndoRecord,
  WorkingData,
} from "../types";
import { prefersReducedMotion, runViewTransition } from "../utils/transitions";

interface MemoriesPageProps {
  lang: Lang;
  health: HealthData | null;
  overview: OverviewData | null;
  working: WorkingData | null;
  undoList: UndoRecord[];
  focusMemId: string | null;
  retractedMemId: string | null;
  restoredMemId: string | null;
  reloadSeq: number;
  searchFocusSeq: number;
  onClearFocus: () => void;
  onClearRetracted: () => void;
  onClearRestored: () => void;
  onNavigate: (tab: NavTab) => void;
  onOpenCreate: (initialFact?: string) => void;
  onMemoryCreated: (memId: string, replayed: boolean) => void;
  onRequestForget: (memId: string) => void;
  onRequestRestore: (record: UndoRecord) => void;
}

function makeQuickKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `q-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function localIsoDate(offsetDays = 0): string {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function monthStartIso(): string {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  return `${y}-${m}-01`;
}

function formatDateBadge(from: string, to: string): string {
  if (from && to) {
    if (from === to) return from;
    if (from.slice(0, 4) === to.slice(0, 4)) {
      return `${from.slice(5)} ~ ${to.slice(5)}`;
    }
    return `${from} ~ ${to}`;
  }
  if (from) return `≥ ${from}`;
  if (to) return `≤ ${to}`;
  return "";
}

const EMPTY_ENTITIES: { entity_id: string; count: number }[] = [];
const EMPTY_WORKING: WorkingData["items"] = [];

export function MemoriesPage({
  lang,
  overview,
  working,
  undoList,
  focusMemId,
  retractedMemId,
  restoredMemId,
  reloadSeq,
  searchFocusSeq,
  onClearFocus,
  onClearRetracted,
  onClearRestored,
  onNavigate,
  onOpenCreate,
  onMemoryCreated,
  onRequestForget,
  onRequestRestore,
}: MemoriesPageProps) {
  // Command Capsule state (draft input text lives inside CommandCapsule for zero typing re-renders)
  const [cmdMode, setCmdMode] = useState<CommandMode>("search");
  const [syncQuery, setSyncQuery] = useState<{ text: string; seq: number }>({ text: "", seq: 0 });
  const [clearQuickSeq, setClearQuickSeq] = useState(0);
  const [cwdText, setCwdText] = useState("");
  const [searchMode, setSearchMode] = useState<SearchMode>("explicit");
  const [topK, setTopK] = useState(10);
  const [debugOpen, setDebugOpen] = useState(false);
  const [searchRes, setSearchRes] = useState<SearchData | null>(null);
  const [searching, setSearching] = useState(false);
  const [quickBusy, setQuickBusy] = useState(false);
  const [emptyQuickText, setEmptyQuickText] = useState("");

  // Spatial observatory state (defaults to virtualized 3D Orbital Ring; manual toggle to Overview Grid)
  const [viewMode, setViewMode] = useState<"orbit" | "grid">("orbit");
  const [orbitResetSeq, setOrbitResetSeq] = useState(0);
  const [activeTone, setActiveTone] = useState<PrismTone>("jade");
  const [constellationPaused, setConstellationPaused] = useState<boolean>(() => prefersReducedMotion());
  const [orbitMoving, setOrbitMoving] = useState(false);

  // Browse & collapsible filters
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [statusFilter, setStatusFilter] = useState<"active" | "superseded" | "retracted" | "all">("active");
  const [typeFilter, setTypeFilter] = useState("");
  const [entityFilter, setEntityFilter] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [browse, setBrowse] = useState<BrowseData | null>(null);
  const [browseItems, setBrowseItems] = useState<MemoryItem[]>([]);
  const [loadingBrowse, setLoadingBrowse] = useState(false);

  // Shared-element expanded reader & evolution chain
  const [selected, setSelected] = useState<MemoryItem | null>(null);
  const [chain, setChain] = useState<TimelineData | null>(null);
  const [morphSourceId, setMorphSourceId] = useState<string | null>(null);
  const [morphTarget, setMorphTarget] = useState(false);
  const [err, setErr] = useState("");

  // Ambient constellation search resonance pulse
  const [pulseEntities, setPulseEntities] = useState<string[]>([]);
  const [pulseSeq, setPulseSeq] = useState(0);

  // Concurrency & race guards (fixes Astra acceptance report items 2 & 5)
  const searchInputRef = useRef<HTMLInputElement>(null);
  const galleryHeadingRef = useRef<HTMLHeadingElement>(null);
  const lastTriggerRef = useRef<HTMLButtonElement | null>(null);
  const lastSubmittedQueryRef = useRef("");

  const searchReqSeqRef = useRef(0);
  const inspectReqSeqRef = useRef(0);
  const browseReqSeqRef = useRef(0);
  const selectionSeqRef = useRef(0);
  const vaultRevRef = useRef(0);
  const knownRetractedRef = useRef<Set<string>>(new Set());
  const selectedIdRef = useRef<string | null>(null);
  const pendingSearchFocusRef = useRef(false);
  const readerOpSeqRef = useRef(0);
  selectedIdRef.current = selected?.mem_id ?? null;

  const restorableByMemId = useMemo(() => {
    const map = new Map<string, UndoRecord>();
    for (const u of undoList) {
      if (!u.undone && !map.has(u.mem_id)) {
        map.set(u.mem_id, u);
      }
    }
    return map;
  }, [undoList]);

  useEffect(() => {
    if (searchFocusSeq > 0) {
      readerOpSeqRef.current += 1;
      inspectReqSeqRef.current += 1;
      pendingSearchFocusRef.current = true;
      setCmdMode("search");
      if (selectedIdRef.current) {
        setSelected(null);
        setChain(null);
        setMorphTarget(false);
        setMorphSourceId(null);
      }
    }
  }, [searchFocusSeq]);

  useEffect(() => {
    if (pendingSearchFocusRef.current && cmdMode === "search" && !selected) {
      pendingSearchFocusRef.current = false;
      searchInputRef.current?.focus();
    }
  }, [searchFocusSeq, cmdMode, selected]);

  const fetchBrowse = useCallback(
    async (cursor = "", append = false) => {
      const reqId = ++browseReqSeqRef.current;
      setLoadingBrowse(true);
      setErr("");
      try {
        const res = await apiPost<BrowseData>("memories/list", {
          status: statusFilter,
          memory_type: typeFilter,
          entity: entityFilter,
          date_from: dateFrom,
          date_to: dateTo,
          limit: 30,
          cursor,
        });
        if (reqId !== browseReqSeqRef.current) return;
        setBrowse(res);
        setBrowseItems((prev) => (append ? [...prev, ...res.items] : res.items));
      } catch (ex) {
        if (reqId !== browseReqSeqRef.current) return;
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      } finally {
        if (reqId === browseReqSeqRef.current) setLoadingBrowse(false);
      }
    },
    [statusFilter, typeFilter, entityFilter, dateFrom, dateTo, lang]
  );

  useEffect(() => {
    void fetchBrowse("", false);
  }, [fetchBrowse, reloadSeq]);

  useEffect(() => {
    setOrbitResetSeq((n) => n + 1);
  }, [statusFilter, typeFilter, entityFilter, dateFrom, dateTo]);

  // Synchronize retracted state across search hits, browse cards, and open reader (Item 2 fix)
  const purgeRetractedEverywhere = useCallback(
    (memId: string, redactedRow?: MemoryItem) => {
      knownRetractedRef.current.add(memId);
      vaultRevRef.current += 1;
      setSearchRes((prev) =>
        prev ? { ...prev, hits: prev.hits.filter((h) => h.mem_id !== memId) } : null
      );
      setBrowseItems((prev) => {
        if (statusFilter === "active") {
          return prev.filter((item) => item.mem_id !== memId);
        }
        if (redactedRow) {
          return prev.map((item) => (item.mem_id === memId ? redactedRow : item));
        }
        return prev;
      });
    },
    [statusFilter]
  );

  const inspectById = useCallback(
    async (memId: string, opts?: { clearOnError?: boolean; openIfFound?: boolean }) => {
      const reqId = ++inspectReqSeqRef.current;
      const revision = vaultRevRef.current;
      try {
        const tl = await apiPost<TimelineData>("timeline", { mem_id: memId, limit: 10 });
        if (reqId !== inspectReqSeqRef.current) return;
        // A concurrent batch check may already have redacted this reader.
        if (revision !== vaultRevRef.current && knownRetractedRef.current.has(memId)) return;
        const found = tl.items.find((i) => i.mem_id === memId);
        if (!found) {
          setChain(null);
          if (opts?.clearOnError) setSelected(null);
          return;
        }
        if (found.status === "retracted" || found.body_redacted) {
          purgeRetractedEverywhere(memId, found);
        }
        setChain(tl);
        if (opts?.openIfFound !== false || selectedIdRef.current === memId) {
          setSelected(found);
        }
      } catch {
        if (reqId !== inspectReqSeqRef.current) return;
        setChain(null);
        if (opts?.clearOnError) setSelected(null);
      }
    },
    [purgeRetractedEverywhere]
  );

  // Single-request batch freshness check (~3ms vs 5x full-vault timeline parses) preserving Item 2 zero-flash guard
  const filterFreshHits = useCallback(
    async (hits: MemoryItem[], searchReqId: number): Promise<MemoryItem[] | null> => {
      if (hits.length === 0) return [];
      const toCheck = hits.map((h) => h.mem_id);
      const revision = vaultRevRef.current;
      let checkedMap: Record<string, MemoryItem | null>;
      try {
        const res = await apiPost<{ items: Record<string, MemoryItem | null> }>("memories/freshness", {
          mem_ids: toCheck,
        });
        checkedMap = res.items;
      } catch (ex) {
        if (searchReqId !== searchReqSeqRef.current) return null;
        // Never publish an unverified search snapshot, even on a transient failure.
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
        return [];
      }
      if (searchReqId !== searchReqSeqRef.current) return null;
      const canRevalidate = revision === vaultRevRef.current;
      let stale = false;
      for (const id of toCheck) {
        const row = checkedMap[id];
        if (!row || row.status !== "active" || row.body_redacted) {
          stale = true;
          purgeRetractedEverywhere(id, row ?? undefined);
          if (selectedIdRef.current === id) {
            setSelected(row ?? null);
            setChain(null);
          }
        } else if (canRevalidate) {
          // A different writer may have restored this ID since the last search.
          knownRetractedRef.current.delete(id);
        }
      }
      if (stale) {
        // The batch contains no history edges. Refresh only the open, redacted reader.
        const id = selectedIdRef.current;
        if (id && checkedMap[id]?.status === "retracted") {
          void inspectById(id, { openIfFound: false });
        }
        void fetchBrowse("", false);
      }
      return hits.filter((h) => !knownRetractedRef.current.has(h.mem_id));
    },
    [purgeRetractedEverywhere, inspectById, fetchBrowse, lang]
  );

  useEffect(() => {
    if (focusMemId) {
      knownRetractedRef.current.delete(focusMemId);
      vaultRevRef.current += 1;
      searchReqSeqRef.current += 1;
      selectionSeqRef.current += 1;
      setSearching(false);
      setSearchRes(null);
      setMorphTarget(false);
      setMorphSourceId(null);
      void inspectById(focusMemId, { openIfFound: true });
      onClearFocus();
    }
  }, [focusMemId, inspectById, onClearFocus]);

  useEffect(() => {
    if (restoredMemId) {
      knownRetractedRef.current.delete(restoredMemId);
      vaultRevRef.current += 1;
      void fetchBrowse("", false);
      onClearRestored();
    }
  }, [restoredMemId, fetchBrowse, onClearRestored]);

  useEffect(() => {
    if (retractedMemId) {
      searchReqSeqRef.current += 1;
      setSearching(false);
      purgeRetractedEverywhere(retractedMemId);
      void fetchBrowse("", false);
      if (selectedIdRef.current === retractedMemId) {
        setSelected((prev) =>
          prev && prev.mem_id === retractedMemId
            ? { ...prev, status: "retracted", body_redacted: true, title: "", fact: "" }
            : prev
        );
        void inspectById(retractedMemId, { clearOnError: true, openIfFound: true });
      } else {
        inspectReqSeqRef.current += 1;
      }
      onClearRetracted();
    }
  }, [retractedMemId, inspectById, onClearRetracted, fetchBrowse, purgeRetractedEverywhere]);

  const runSearch = useCallback(
    async (rawQuery: string, modeOverride?: SearchMode) => {
      const q = rawQuery.trim();
      lastSubmittedQueryRef.current = q;
      if (!q) {
        searchReqSeqRef.current += 1;
        inspectReqSeqRef.current += 1;
        setSearching(false);
        setSearchRes(null);
        return;
      }
      const reqId = ++searchReqSeqRef.current;
      const selAtStart = selectionSeqRef.current;
      inspectReqSeqRef.current += 1;

      const effMode = modeOverride ?? searchMode;
      if (modeOverride) setSearchMode(modeOverride);
      setSearching(true);
      setErr("");
      try {
        const body: Record<string, unknown> = {
          query: q,
          mode: effMode,
          top_k: effMode === "hook" ? Math.min(topK, 3) : topK,
        };
        if (cwdText.trim()) body.cwd = cwdText.trim();
        const data = await apiPost<SearchData>("search", body);
        if (reqId !== searchReqSeqRef.current) return;

        const freshHits = await filterFreshHits(data.hits, reqId);
        if (freshHits === null || reqId !== searchReqSeqRef.current) return;

        const nextRes: SearchData = {
          ...data,
          hits: freshHits,
          empty_reason: freshHits.length === 0 && !data.empty_reason ? "no_match" : data.empty_reason,
        };
        setSearchRes(nextRes);
        setOrbitResetSeq((n) => n + 1);

        if (freshHits.length === 0) {
          if (selectionSeqRef.current === selAtStart) {
            inspectReqSeqRef.current += 1;
            setSelected(null);
            setChain(null);
          }
        } else {
          const hitEntities = Array.from(
            new Set([
              ...(data.trace.query_entities ?? []),
              ...freshHits.flatMap((h) => h.entity_ids ?? []),
            ])
          );
          setPulseEntities(hitEntities);
          setPulseSeq((n) => n + 1);
        }
      } catch (ex) {
        if (reqId !== searchReqSeqRef.current) return;
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      } finally {
        if (reqId === searchReqSeqRef.current) setSearching(false);
      }
    },
    [searchMode, topK, cwdText, filterFreshHits, lang]
  );

  const handleSubmitSearch = useCallback(
    (q: string) => {
      void runSearch(q);
    },
    [runSearch]
  );

  const clearSearch = useCallback(() => {
    searchReqSeqRef.current += 1;
    inspectReqSeqRef.current += 1;
    lastSubmittedQueryRef.current = "";
    setSearching(false);
    setSyncQuery((prev) => ({ text: "", seq: prev.seq + 1 }));
    setSearchRes(null);
    setOrbitResetSeq((n) => n + 1);
  }, []);

  const submitQuickFact = useCallback(
    async (rawFact: string) => {
      const fact = rawFact.trim();
      if (!fact) {
        onOpenCreate("");
        return;
      }
      setQuickBusy(true);
      setErr("");
      try {
        const res = await apiPost<{ ok: boolean; mem_id: string; idempotent_replay?: boolean }>("memories/create", {
          fact,
          memory_type: "fact",
          section: "样本",
          idempotency_key: makeQuickKey(),
        });
        setEmptyQuickText("");
        setClearQuickSeq((n) => n + 1);
        setStatusFilter("active");
        setCmdMode("search");
        setPulseEntities([]);
        setPulseSeq((n) => n + 1);
        onMemoryCreated(res.mem_id, Boolean(res.idempotent_replay));
      } catch (ex) {
        setErr(errorLabel(lang, ex instanceof ApiError ? ex.code : "operation_failed"));
      } finally {
        setQuickBusy(false);
      }
    },
    [lang, onOpenCreate, onMemoryCreated]
  );

  function handleEmptyQuickSave(e: FormEvent) {
    e.preventDefault();
    void submitQuickFact(emptyQuickText);
  }

  const toggleDebug = useCallback(() => setDebugOpen((v) => !v), []);
  const toggleConstellation = useCallback(() => setConstellationPaused((v) => !v), []);
  const noopEntitySelect = useCallback(() => undefined, []);

  // Open card into centered Reading Stage via native View Transitions shared-element morph
  const openCard = useCallback(
    (item: MemoryItem, triggerEl: HTMLButtonElement | null) => {
      const opSeq = ++readerOpSeqRef.current;
      selectionSeqRef.current += 1;
      lastTriggerRef.current = triggerEl;
      setMorphSourceId(item.mem_id);
      setMorphTarget(false);

      window.requestAnimationFrame(() => {
        if (opSeq !== readerOpSeqRef.current) return;
        void runViewTransition(() => {
          if (opSeq !== readerOpSeqRef.current) return;
          setMorphSourceId(null);
          setMorphTarget(true);
          setSelected((prev) => prev?.mem_id === item.mem_id ? prev : item);
        });
      });
      void inspectById(item.mem_id, { openIfFound: true });
    },
    [inspectById]
  );

  const closeReader = useCallback(() => {
    const closingId = selectedIdRef.current;
    if (!closingId) return;
    const opSeq = ++readerOpSeqRef.current;
    inspectReqSeqRef.current += 1;
    setMorphTarget(true);

    void runViewTransition(() => {
      setSelected(null);
      setChain(null);
      setMorphTarget(false);
      setMorphSourceId(closingId);
    }).finally(() => {
      if (opSeq !== readerOpSeqRef.current) return;
      setMorphSourceId(null);
      const trigger = lastTriggerRef.current;
      if (trigger && trigger.isConnected) {
        trigger.focus({ preventScroll: true });
      } else {
        galleryHeadingRef.current?.focus({ preventScroll: true });
      }
    });
  }, []);

  const displayedList = searchRes ? searchRes.hits : browseItems;

  const selectedIndex = useMemo(() => {
    if (!selected) return -1;
    return displayedList.findIndex((x) => x.mem_id === selected.mem_id);
  }, [displayedList, selected]);

  const stepReader = useCallback(
    (delta: -1 | 1) => {
      const nextIdx = selectedIndex + delta;
      if (nextIdx < 0 || nextIdx >= displayedList.length) return;
      const nextItem = displayedList[nextIdx];
      selectionSeqRef.current += 1;
      setMorphTarget(false);
      setSelected(nextItem);
      void inspectById(nextItem.mem_id, { openIfFound: true });
    },
    [selectedIndex, displayedList, inspectById]
  );

  const handleFilterEntityFromReader = useCallback((entityId: string) => {
    inspectReqSeqRef.current += 1;
    readerOpSeqRef.current += 1;
    setSelected(null);
    setChain(null);
    setMorphTarget(false);
    setMorphSourceId(null);
    searchReqSeqRef.current += 1;
    setSearching(false);
    setSearchRes(null);
    setSyncQuery((prev) => ({ text: "", seq: prev.seq + 1 }));
    setEntityFilter(entityId);
    setOrbitResetSeq((n) => n + 1);
  }, []);

  const handleLoadMore = useCallback(() => {
    if (browse?.next_cursor) {
      void fetchBrowse(browse.next_cursor, true);
    }
  }, [browse?.next_cursor, fetchBrowse]);

  const totalMemories = overview?.vault_stats?.total_memories ?? browseItems.length;
  const activeCount = overview?.vault_stats?.active_memories ?? browse?.facets.status.active ?? 0;
  const entitiesCount = overview?.vault_stats?.entities_count ?? browse?.facets.entities.length ?? 0;
  const isEmptyVault = overview !== null && totalMemories === 0 && !searchRes && !loadingBrowse;
  const pendingProposals = overview?.pending_proposals ?? 0;
  const selectedRestore = selected?.status === "retracted" ? restorableByMemId.get(selected.mem_id) : undefined;
  const facetEntities = browse?.facets.entities ?? EMPTY_ENTITIES;
  const workingItems = working?.items ?? EMPTY_WORKING;

  const activeFilterCount =
    (statusFilter !== "active" ? 1 : 0) +
    (typeFilter ? 1 : 0) +
    (entityFilter ? 1 : 0) +
    (dateFrom || dateTo ? 1 : 0);

  const todayIso = localIsoDate(0);
  const datePresets = [
    { id: "all", label: t(lang, "allDates"), from: "", to: "" },
    { id: "7d", label: t(lang, "dateLast7"), from: localIsoDate(-6), to: todayIso },
    { id: "30d", label: t(lang, "dateLast30"), from: localIsoDate(-29), to: todayIso },
    { id: "90d", label: t(lang, "dateLast90"), from: localIsoDate(-89), to: todayIso },
    { id: "month", label: t(lang, "dateThisMonth"), from: monthStartIso(), to: todayIso },
  ] as const;

  function handleDateFromChange(next: string) {
    setDateFrom(next);
    if (next && dateTo && next > dateTo) setDateTo(next);
  }

  function handleDateToChange(next: string) {
    setDateTo(next);
    if (next && dateFrom && next < dateFrom) setDateFrom(next);
  }

  // Serene Empty Vault Welcome Observatory
  if (isEmptyVault) {
    return (
      <div className="mc-observatory mc-observatory-empty pb-24" data-tone="jade">
        <div className="mc-observatory-lightwell" aria-hidden="true" />
        <div className="mc-observatory-caustic" aria-hidden="true" />

        <section className="mc-stage-hero relative z-10">
          <MemoryConstellation
            lang={lang}
            entities={EMPTY_ENTITIES}
            items={browseItems}
            workingItems={EMPTY_WORKING}
            activeEntity=""
            pulseEntities={pulseEntities}
            pulseSeq={pulseSeq}
            isEmpty
            onSelectEntity={noopEntitySelect}
          />

          <div className="relative z-10 w-full max-w-[680px] flex flex-col items-center text-center space-y-6">
            <div className="mc-eyebrow inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[var(--bg-glass)] border border-[var(--border)]">
              <Sparkles className="w-3.5 h-3.5 text-[var(--accent)]" aria-hidden="true" />
              <span>{t(lang, "appTag")}</span>
            </div>

            <div className="space-y-3 max-w-xl">
              <h1 className="mc-editorial-hero text-[36px] sm:text-[48px]">
                {t(lang, "heroEmptyTitle")}
              </h1>
              <p className="mc-balance text-[14.5px] text-[var(--fg-secondary)] leading-relaxed">
                {t(lang, "welcomeSub")}
              </p>
            </div>

            <form onSubmit={handleEmptyQuickSave} className="mc-command-shell p-2 w-full">
              <div className="flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
                <input
                  type="text"
                  className="mc-command-input flex-1 bg-transparent px-4 py-2.5 text-[14.5px] text-[var(--fg)] placeholder:text-[var(--fg-muted)] focus:outline-none"
                  placeholder={t(lang, "welcomeFirstPlaceholder")}
                  value={emptyQuickText}
                  onChange={(e) => setEmptyQuickText(e.target.value)}
                />
                <button type="submit" className="mc-btn mc-btn-primary !py-2.5 !px-5" disabled={quickBusy}>
                  <Plus className="w-4 h-4" aria-hidden="true" />
                  <span>{t(lang, "welcomeFirstBtn")}</span>
                </button>
              </div>
            </form>

            {err && (
              <div role="alert" className="rounded-2xl px-4 py-2.5 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
                {err}
              </div>
            )}
          </div>
        </section>

        <section className="relative z-10 max-w-[960px] mx-auto px-5 sm:px-8 grid grid-cols-1 sm:grid-cols-3 gap-5">
          {[
            { num: "01", title: t(lang, "step1Title"), desc: t(lang, "step1Desc"), onClick: () => onOpenCreate("") },
            { num: "02", title: t(lang, "step2Title"), desc: t(lang, "step2Desc"), onClick: () => onNavigate("profile") },
            { num: "03", title: t(lang, "step3Title"), desc: t(lang, "step3Desc"), onClick: () => onNavigate("settings") },
          ].map((step) => (
            <button
              key={step.num}
              type="button"
              onClick={step.onClick}
              className="mc-gallery-card p-6 text-left cursor-pointer space-y-3"
            >
              <div className="mc-numeral text-[28px] text-[var(--accent)]">{step.num}</div>
              <div className="mc-serif text-[18px] font-medium text-[var(--fg)]">{step.title}</div>
              <p className="text-[13px] text-[var(--fg-secondary)] leading-relaxed">{step.desc}</p>
            </button>
          ))}
        </section>
      </div>
    );
  }

  function renderEmptyReason() {
    if (err || !searchRes || searchRes.hits.length > 0) return null;
    const reason = searchRes.empty_reason || "no_match";
    const map: Record<string, string> = {
      privacy: t(lang, "emptyPrivacy"),
      no_index: t(lang, "emptyNoIndex"),
      index_unsynced: t(lang, "emptyUnsynced"),
      policy_blocked: t(lang, "emptyPolicy"),
      daemon_timeout: t(lang, "emptyTimeout"),
      no_match: t(lang, "emptyNoMatch"),
    };
    return (
      <div className="mc-glass-panel p-10 text-center space-y-4 max-w-xl mx-auto my-12">
        <p className="text-sm text-[var(--fg-secondary)] leading-relaxed">
          {map[reason] ?? t(lang, "emptyNoMatch")}
        </p>
        {reason === "policy_blocked" && searchMode === "hook" && (
          <button
            type="button"
            className="mc-btn mc-btn-primary"
            onClick={() => void runSearch(lastSubmittedQueryRef.current, "explicit")}
          >
            {t(lang, "tryExplicitBtn")}
          </button>
        )}
      </div>
    );
  }

  return (
    <section
      className="mc-observatory"
      data-tone={activeTone}
      data-view={viewMode}
      aria-label="Memory observatory"
    >
      {/* Sculpted Architectural Lightwell + Active Category Caustic Orb + Fixed-Viewport Ambient Starfield */}
      <div className="mc-observatory-lightwell" aria-hidden="true" />
      <div className="mc-observatory-caustic" aria-hidden="true" />
      <MemoryConstellation
        lang={lang}
        entities={facetEntities}
        items={browseItems}
        workingItems={workingItems}
        activeEntity={entityFilter}
        pulseEntities={pulseEntities}
        pulseSeq={pulseSeq}
        isEmpty={false}
        ambient
        paused={constellationPaused || orbitMoving}
        onSelectEntity={noopEntitySelect}
      />

      {/* Compact Top Command & Observatory Control Bar */}
      <div className="relative z-20 max-w-[1140px] mx-auto w-full px-5 sm:px-8 pt-2 sm:pt-3 space-y-3">
        <div className="flex justify-center">
          <CommandCapsule
            lang={lang}
            mode={cmdMode}
            syncQuery={syncQuery}
            clearQuickSeq={clearQuickSeq}
            cwdText={cwdText}
            searchMode={searchMode}
            topK={topK}
            debugOpen={debugOpen}
            searching={searching}
            quickBusy={quickBusy}
            searchRes={searchRes}
            searchInputRef={searchInputRef}
            onModeChange={setCmdMode}
            onCwdChange={setCwdText}
            onSearchModeChange={setSearchMode}
            onTopKChange={setTopK}
            onToggleDebug={toggleDebug}
            onSubmitSearch={handleSubmitSearch}
            onClearSearch={clearSearch}
            onSubmitQuick={submitQuickFact}
            onOpenFullCreate={onOpenCreate}
          />
        </div>

        {/* Clean Architectural Sub-Header */}
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex items-center gap-2.5 flex-wrap min-w-0">
            <h1
              ref={galleryHeadingRef}
              tabIndex={-1}
              className="mc-serif text-[20px] sm:text-[22px] font-medium tracking-[-0.02em] text-[var(--fg)] focus:outline-none leading-none"
            >
              {searchRes ? t(lang, "gallerySearchTitle") : t(lang, "galleryTitle")}
            </h1>

            <span className="text-[11.5px] font-mono text-[var(--fg-muted)] tabular-nums">
              {searchRes
                ? searchRes.hits.length
                : `${browse?.total_filtered ?? activeCount} ${t(lang, "heroPulseMemories")} · ${entitiesCount} ${t(
                    lang,
                    "heroPulseEntities"
                  )}`}
            </span>

            {!searchRes && entityFilter && (
              <button
                type="button"
                onClick={() => setEntityFilter("")}
                className="mc-pill mc-pill-accent cursor-pointer font-mono text-[11px]"
              >
                <span>{entityFilter}</span>
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
            {!searchRes && typeFilter && (
              <button
                type="button"
                onClick={() => setTypeFilter("")}
                className="mc-pill mc-pill-accent cursor-pointer text-[11px]"
              >
                <span>{typeLabel(lang, typeFilter)}</span>
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
            {!searchRes && (dateFrom || dateTo) && (
              <button
                type="button"
                onClick={() => {
                  setDateFrom("");
                  setDateTo("");
                }}
                className="mc-pill mc-pill-accent cursor-pointer font-mono text-[11px] tabular-nums"
              >
                <Calendar className="w-3 h-3" aria-hidden="true" />
                <span>{formatDateBadge(dateFrom, dateTo)}</span>
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
            {!searchRes && statusFilter !== "active" && (
              <button
                type="button"
                onClick={() => setStatusFilter("active")}
                className="mc-pill mc-pill-warn cursor-pointer text-[11px]"
              >
                <span>{statusFilter}</span>
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}

            {!searchRes && pendingProposals > 0 && (
              <button
                type="button"
                onClick={() => onNavigate("profile")}
                className="mc-focus-chip mc-focus-chip-accent !py-1 !px-2.5 !text-[11.5px] hidden sm:inline-flex"
              >
                <span className="tabular-nums">
                  {pendingProposals} {t(lang, pendingProposals === 1 ? "pendingBannerChipSingle" : "pendingBannerChip")}
                </span>
                <ArrowRight className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <div className="mc-mode-switch" role="group" aria-label="View layout">
              <button
                type="button"
                className="mc-mode-btn inline-flex items-center gap-1.5"
                aria-pressed={viewMode === "orbit"}
                onClick={() => setViewMode("orbit")}
              >
                <Orbit className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{t(lang, "viewOrbit")}</span>
              </button>
              <button
                type="button"
                className="mc-mode-btn inline-flex items-center gap-1.5"
                aria-pressed={viewMode === "grid"}
                onClick={() => setViewMode("grid")}
              >
                <LayoutGrid className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{t(lang, "viewGrid")}</span>
              </button>
            </div>

            {searchRes ? (
              <button type="button" className="mc-btn !py-1.5 text-xs" onClick={clearSearch}>
                <X className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{t(lang, "clearSearch")}</span>
              </button>
            ) : (
              <button
                type="button"
                className={`mc-btn !py-1.5 text-xs ${filtersOpen || activeFilterCount > 0 ? "mc-pill-accent" : ""}`}
                aria-expanded={filtersOpen}
                onClick={() => setFiltersOpen((v) => !v)}
              >
                <ListFilter className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{t(lang, "galleryFilterBtn")}</span>
                {activeFilterCount > 0 && (
                  <span className="font-mono text-[11px] tabular-nums">({activeFilterCount})</span>
                )}
              </button>
            )}
          </div>
        </div>

        {/* Collapsible Editorial Filter Tray — strictly inert when closed */}
        {!searchRes && browse && (
          <div
            className="mc-collapse"
            data-open={filtersOpen ? "true" : "false"}
            aria-hidden={!filtersOpen}
            inert={!filtersOpen}
          >
            <div className="mc-collapse-inner">
              <div className="mc-glass-panel p-5 space-y-4">
                <div className="flex flex-wrap items-center gap-2">
                  {(["active", "superseded", "retracted", "all"] as const).map((st) => {
                    const labelMap = {
                      active: `${t(lang, "statusActive")} (${browse.facets.status.active})`,
                      superseded: `${t(lang, "statusSuperseded")} (${browse.facets.status.superseded})`,
                      retracted: `${t(lang, "statusRetracted")} (${browse.facets.status.retracted})`,
                      all: t(lang, "statusAll"),
                    };
                    const active = statusFilter === st;
                    return (
                      <button
                        key={st}
                        type="button"
                        onClick={() => setStatusFilter(st)}
                        className={`mc-pill cursor-pointer tabular-nums ${
                          active ? "mc-pill-accent font-semibold" : "hover:border-[var(--border-strong)]"
                        }`}
                      >
                        {labelMap[st]}
                      </button>
                    );
                  })}

                  {activeFilterCount > 0 && (
                    <button
                      type="button"
                      className="mc-btn mc-btn-ghost !py-1 !px-2.5 text-xs ml-auto"
                      onClick={() => {
                        setStatusFilter("active");
                        setTypeFilter("");
                        setEntityFilter("");
                        setDateFrom("");
                        setDateTo("");
                      }}
                    >
                      {t(lang, "galleryResetFilters")}
                    </button>
                  )}
                </div>

                {/* Date Range Presets + Precision Custom Date Inputs (cleanly left-aligned with other rows) */}
                <div className="flex flex-wrap items-center justify-between gap-2.5 pt-2.5 border-t border-[var(--border)]">
                  <div className="flex flex-wrap items-center gap-1.5">
                    {datePresets.map((preset) => {
                      const active = dateFrom === preset.from && dateTo === preset.to;
                      return (
                        <button
                          key={preset.id}
                          type="button"
                          onClick={() => {
                            setDateFrom(preset.from);
                            setDateTo(preset.to);
                          }}
                          className={`mc-pill cursor-pointer text-[11.5px] ${
                            active ? "mc-pill-accent font-medium" : "hover:border-[var(--border-strong)]"
                          }`}
                        >
                          {preset.label}
                        </button>
                      );
                    })}
                  </div>

                  <div className="mc-date-range-group">
                    <label className="sr-only" htmlFor="mc-date-from">
                      {t(lang, "dateFromLabel")}
                    </label>
                    <input
                      id="mc-date-from"
                      type="date"
                      className="mc-date-input"
                      aria-label={t(lang, "dateFromLabel")}
                      min={browse.date_bounds?.min || undefined}
                      max={dateTo || browse.date_bounds?.max || undefined}
                      value={dateFrom}
                      onChange={(e) => handleDateFromChange(e.target.value)}
                    />
                    <span className="text-[11px] text-[var(--fg-muted)] select-none px-0.5">
                      {t(lang, "dateRangeSep")}
                    </span>
                    <label className="sr-only" htmlFor="mc-date-to">
                      {t(lang, "dateToLabel")}
                    </label>
                    <input
                      id="mc-date-to"
                      type="date"
                      className="mc-date-input"
                      aria-label={t(lang, "dateToLabel")}
                      min={dateFrom || browse.date_bounds?.min || undefined}
                      max={browse.date_bounds?.max || undefined}
                      value={dateTo}
                      onChange={(e) => handleDateToChange(e.target.value)}
                    />
                    {(dateFrom || dateTo) && (
                      <button
                        type="button"
                        className="p-1 rounded-full text-[var(--fg-muted)] hover:text-[var(--fg)] hover:bg-[var(--bg-subtle)] cursor-pointer transition-colors"
                        aria-label={t(lang, "allDates")}
                        onClick={() => {
                          setDateFrom("");
                          setDateTo("");
                        }}
                      >
                        <X className="w-3 h-3" aria-hidden="true" />
                      </button>
                    )}
                  </div>
                </div>

                {Object.keys(browse.facets.types).length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-[var(--border)]">
                    <button
                      type="button"
                      onClick={() => setTypeFilter("")}
                      className={`mc-pill cursor-pointer text-[11.5px] ${!typeFilter ? "mc-pill-accent" : ""}`}
                    >
                      {t(lang, "allTypes")}
                    </button>
                    {Object.entries(browse.facets.types).map(([mt, cnt]) => (
                      <button
                        key={mt}
                        type="button"
                        onClick={() => setTypeFilter((prev) => (prev === mt ? "" : mt))}
                        className={`mc-pill cursor-pointer text-[11.5px] tabular-nums ${
                          typeFilter === mt ? "mc-pill-accent" : ""
                        }`}
                      >
                        {typeLabel(lang, mt)} ({cnt})
                      </button>
                    ))}
                  </div>
                )}

                {browse.facets.entities.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-[var(--border)]">
                    <button
                      type="button"
                      onClick={() => setEntityFilter("")}
                      className={`mc-pill cursor-pointer text-[11.5px] ${!entityFilter ? "mc-pill-accent" : ""}`}
                    >
                      {t(lang, "allEntities")}
                    </button>
                    {browse.facets.entities.slice(0, 20).map((ent) => (
                      <button
                        key={ent.entity_id}
                        type="button"
                        onClick={() =>
                          setEntityFilter((prev) => (prev === ent.entity_id ? "" : ent.entity_id))
                        }
                        className={`mc-pill cursor-pointer text-[11px] font-mono tabular-nums ${
                          entityFilter === ent.entity_id ? "mc-pill-accent" : ""
                        }`}
                      >
                        {ent.entity_id} ({ent.count})
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}

        {/* Calm Search Diagnostic Notices */}
        {searchRes?.degraded_reason && (
          <div role="status" className="mc-glass-panel px-4 py-3 bg-[var(--warn-soft)] text-[var(--warn)] text-xs flex items-center gap-2.5">
            <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
            <span>
              {searchRes.degraded_reason === "daemon_protocol_mismatch"
                ? t(lang, "degradedMismatch")
                : t(lang, "degradedTimeout")}
            </span>
          </div>
        )}

        {searchRes?.cwd_unmatched && (
          <div className="text-xs text-[var(--fg-muted)] px-1">{t(lang, "cwdUnmatchedHint")}</div>
        )}

        {searchRes && searchRes.hits.length > 0 && searchRes.uncertain && (
          <div role="status" className="rounded-2xl border border-[var(--warn-soft)] bg-[var(--warn-soft)] px-5 py-3 text-xs text-[var(--warn)] flex items-start gap-2.5">
            <Info className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
            <div className="space-y-0.5">
              <div className="font-semibold">{t(lang, "uncertainTitle")}</div>
              <div className="opacity-90">
                {searchRes.uncertainty_reason === "unmatched_identifier"
                  ? t(lang, "uncertainIdentifier")
                  : t(lang, "uncertainWeak")}
              </div>
            </div>
          </div>
        )}

        {err && (
          <div role="alert" className="rounded-2xl px-4 py-3 text-xs bg-[var(--danger-soft)] text-[var(--danger)]">
            {err}
          </div>
        )}
      </div>

      {/* Main Spatial Stage: Virtualized 3D Optical Orbital Ring OR Smooth Overview Grid */}
      <div className="relative z-10 flex-1 flex flex-col justify-center w-full pb-20 md:pb-6">
        {renderEmptyReason()}

        {displayedList.length > 0 && viewMode === "orbit" && (
          <MemoryRingCarousel
            lang={lang}
            items={displayedList}
            resetSeq={orbitResetSeq}
            selectedId={selected?.mem_id ?? null}
            morphSourceId={morphSourceId}
            restorableByMemId={restorableByMemId}
            hasMore={!searchRes && Boolean(browse?.has_more)}
            loadingMore={loadingBrowse}
            constellationPaused={constellationPaused}
            onToggleConstellation={toggleConstellation}
            onActiveToneChange={setActiveTone}
            onOrbitMotionChange={setOrbitMoving}
            onLoadMore={!searchRes && browse?.has_more ? handleLoadMore : undefined}
            onOpen={openCard}
            onRequestRestore={onRequestRestore}
          />
        )}

        {displayedList.length > 0 && viewMode === "grid" && (
          <div className="max-w-[1180px] mx-auto w-full px-5 sm:px-8 pt-3 pb-16 space-y-6">
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
              {displayedList.map((item, idx) => (
                <MemoryCard
                  key={item.mem_id}
                  lang={lang}
                  item={item}
                  index={idx}
                  isSelected={selected?.mem_id === item.mem_id}
                  isMorphSource={morphSourceId === item.mem_id}
                  isOpened={selected?.mem_id === item.mem_id}
                  restoreRecord={item.status === "retracted" ? restorableByMemId.get(item.mem_id) : undefined}
                  onOpen={openCard}
                  onRequestRestore={onRequestRestore}
                />
              ))}
            </div>

            <div className="flex items-center justify-between pt-2">
              {!searchRes && browse?.has_more ? (
                <>
                  <span className="text-xs font-mono text-[var(--fg-muted)] tabular-nums">
                    {t(lang, "showingCount")} {browseItems.length} {t(lang, "ofTotal")} {browse.total_filtered}
                  </span>
                  <button
                    type="button"
                    className="mc-btn"
                    disabled={loadingBrowse}
                    onClick={handleLoadMore}
                  >
                    {t(lang, "loadMore")}
                  </button>
                </>
              ) : (
                <div />
              )}
              <button
                type="button"
                className="mc-btn mc-btn-ghost !py-1 !px-2.5 text-[11px] bg-[var(--bg-glass)] border border-[var(--border)] hidden sm:inline-flex"
                onClick={toggleConstellation}
              >
                {constellationPaused ? (
                  <Play className="w-3 h-3" aria-hidden="true" />
                ) : (
                  <Pause className="w-3 h-3" aria-hidden="true" />
                )}
                <span>{constellationPaused ? t(lang, "constellationPlay") : t(lang, "constellationPause")}</span>
              </button>
            </div>
          </div>
        )}

        {!searchRes && !loadingBrowse && displayedList.length === 0 && (
          <div className="max-w-xl mx-auto px-5 my-12">
            <div className="mc-glass-panel p-12 text-center text-xs text-[var(--fg-muted)]">
              {t(lang, "noMemoriesYet")}
            </div>
          </div>
        )}
      </div>

      {/* Centered Shared-Element Reading Stage */}
      <MemoryReaderModal
        lang={lang}
        item={selected}
        chain={chain}
        debugOpen={debugOpen}
        morphTarget={morphTarget}
        currentIndex={selectedIndex}
        totalCount={displayedList.length}
        restoreRecord={selectedRestore}
        onClose={closeReader}
        onStep={stepReader}
        onInspectId={(id) => {
          selectionSeqRef.current += 1;
          setMorphTarget(false);
          void inspectById(id, { openIfFound: true });
        }}
        onFilterEntity={handleFilterEntityFromReader}
        onRequestForget={onRequestForget}
        onRequestRestore={onRequestRestore}
      />
    </section>
  );
}
