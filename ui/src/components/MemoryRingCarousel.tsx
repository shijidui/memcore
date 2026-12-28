import {
  type KeyboardEvent,
  type PointerEvent,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { ArrowUpRight, ChevronLeft, ChevronRight, Pause, Play, RotateCcw } from "lucide-react";
import { t, typeLabel } from "../i18n";
import type { Lang, MemoryItem, UndoRecord } from "../types";
import { prefersReducedMotion, updateSpecularPointer } from "../utils/transitions";
import { MemoryGlyph, type PrismTone, categoryTone } from "./MemoryGlyph";

interface MemoryRingCarouselProps {
  lang: Lang;
  items: MemoryItem[];
  resetSeq: number;
  selectedId: string | null;
  morphSourceId: string | null;
  restorableByMemId: Map<string, UndoRecord>;
  hasMore?: boolean;
  loadingMore?: boolean;
  constellationPaused?: boolean;
  onToggleConstellation?: () => void;
  onActiveToneChange?: (tone: PrismTone) => void;
  onOrbitMotionChange?: (moving: boolean) => void;
  onLoadMore?: () => void;
  onOpen: (item: MemoryItem, triggerEl: HTMLButtonElement | null) => void;
  onRequestRestore: (record: UndoRecord) => void;
}

function normIdx(raw: number, n: number): number {
  if (n <= 0) return 0;
  return ((raw % n) + n) % n;
}

function wrapDelta(idx: number, pos: number, n: number): number {
  if (n <= 2) return idx - pos;
  let d = ((idx - pos) % n + n) % n;
  if (d > n / 2) d -= n;
  return d;
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

const PERSPECTIVE_PX = 1080;
const MOUNT_RADIUS = 3; // Mount at most 7 cards in DOM regardless of vault size (O(1) DOM + GPU)
const PILL_WINDOW_RADIUS = 36;

export const MemoryRingCarousel = memo(function MemoryRingCarousel({
  lang,
  items,
  resetSeq,
  selectedId,
  morphSourceId,
  restorableByMemId,
  hasMore,
  loadingMore,
  constellationPaused,
  onToggleConstellation,
  onActiveToneChange,
  onOrbitMotionChange,
  onLoadMore,
  onOpen,
  onRequestRestore,
}: MemoryRingCarouselProps) {
  const n = items.length;
  const [activeIndex, setActiveIndex] = useState(0);
  const [dragging, setDragging] = useState(false);

  const stageRef = useRef<HTMLDivElement>(null);
  const floorRotorRef = useRef<SVGGElement>(null);
  const slotRefs = useRef<Map<number, HTMLDivElement>>(new Map());
  const cardRefs = useRef<Map<number, HTMLElement>>(new Map());
  const btnRefs = useRef<Map<number, HTMLButtonElement>>(new Map());
  const followFocusRef = useRef(false);
  const indexScrollRef = useRef<HTMLDivElement>(null);
  const pillRefs = useRef<Map<number, HTMLButtonElement>>(new Map());

  // Continuous floating-point physics state (card-index space)
  const posRef = useRef(0);
  const velRef = useRef(0);
  const targetRef = useRef<number | null>(null);
  const rafRef = useRef<number>(0);
  const lastFrameRef = useRef<number>(0);
  const wheelTimerRef = useRef<number>(0);
  const activeIdxRef = useRef(0);
  const centeredMemIdRef = useRef<string | null>(null);
  const lastResetSeqRef = useRef(resetSeq);
  const movingRef = useRef(false);
  const onActiveToneRef = useRef(onActiveToneChange);
  onActiveToneRef.current = onActiveToneChange;
  const onMotionRef = useRef(onOrbitMotionChange);
  onMotionRef.current = onOrbitMotionChange;

  const dragRef = useRef<{
    pointerId: number | null;
    startX: number;
    lastX: number;
    lastTs: number;
    moved: boolean;
  }>({ pointerId: null, startX: 0, lastX: 0, lastTs: 0, moved: false });
  const suppressClickRef = useRef(false);

  const nRef = useRef(n);
  nRef.current = n;
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const setOrbitMoving = useCallback((moving: boolean) => {
    if (movingRef.current !== moving) {
      movingRef.current = moving;
      onMotionRef.current?.(moving);
    }
  }, []);

  // Precomputed 72 degree tick lines for the rotating 3D perspective floor ring
  const floorTicks = useMemo(() => {
    const out: { x1: string; y1: string; x2: string; y2: string; major: boolean }[] = [];
    for (let i = 0; i < 72; i++) {
      const a = (i * 5 * Math.PI) / 180;
      const major = i % 6 === 0;
      const rIn = major ? 344 : 356;
      const rOut = major ? 372 : 368;
      out.push({
        x1: (400 + Math.cos(a) * rIn).toFixed(1),
        y1: (400 + Math.sin(a) * rIn).toFixed(1),
        x2: (400 + Math.cos(a) * rOut).toFixed(1),
        y2: (400 + Math.sin(a) * rOut).toFixed(1),
        major,
      });
    }
    return out;
  }, []);

  // O(1) visible card window (<= 7 mounted slots even with 500+ loaded memories)
  const visibleCardIndices = useMemo(() => {
    if (n === 0) return [];
    if (n <= MOUNT_RADIUS * 2 + 1) {
      return Array.from({ length: n }, (_, i) => i);
    }
    const set = new Set<number>();
    for (let offset = -MOUNT_RADIUS; offset <= MOUNT_RADIUS; offset++) {
      set.add(normIdx(activeIndex + offset, n));
    }
    return Array.from(set).sort((a, b) => a - b);
  }, [n, activeIndex]);

  // Keep quick-index pill strip bounded when user loads many pages (> 80 items)
  const visiblePillIndices = useMemo(() => {
    if (n <= PILL_WINDOW_RADIUS * 2 + 8) {
      return Array.from({ length: n }, (_, i) => i);
    }
    const start = Math.max(0, activeIndex - PILL_WINDOW_RADIUS);
    const end = Math.min(n - 1, activeIndex + PILL_WINDOW_RADIUS);
    const list: number[] = [];
    if (start > 0) list.push(0);
    for (let i = start; i <= end; i++) list.push(i);
    if (end < n - 1) list.push(n - 1);
    return list;
  }, [n, activeIndex]);

  const paintSlots = useCallback(() => {
    const count = nRef.current;
    const stage = stageRef.current;
    if (!stage || count === 0) return;

    const width = stage.clientWidth || 1280;
    const isNarrow = width < 640;
    const isMid = width >= 640 && width < 1040;

    // True convex 3D orbital coordinates (perspective-verified for zero card-on-card overlap)
    const worldRadiusX = isNarrow
      ? width * 0.95
      : isMid
      ? Math.min(width * 0.74, 780)
      : Math.min(width * 0.73, 1050);
    const stepAngle = isNarrow ? 0.58 : 0.54;
    const maxZDepth = isNarrow ? 440 : 760;
    const arcLiftY = isNarrow ? 54 : 118;

    const pos = posRef.current;
    const nearest = count <= 2 ? clamp(Math.round(pos), 0, count - 1) : normIdx(Math.round(pos), count);
    if (nearest !== activeIdxRef.current) {
      // Remember focus before virtualization can remove or inert the old card.
      followFocusRef.current = stage.contains(document.activeElement);
      activeIdxRef.current = nearest;
      const curItem = itemsRef.current[nearest];
      centeredMemIdRef.current = curItem?.mem_id ?? null;
      setActiveIndex(nearest);
      onActiveToneRef.current?.(categoryTone(curItem?.memory_type));
    }

    if (floorRotorRef.current) {
      const dialDeg = -pos * 18;
      floorRotorRef.current.style.transform = `rotate(${dialDeg.toFixed(2)}deg)`;
    }

    // Iterate ONLY over the <= 7 mounted slots (O(1) per frame!)
    for (const [i, slot] of slotRefs.current.entries()) {
      const card = cardRefs.current.get(i);
      const d = wrapDelta(i, pos, count);
      const absD = Math.abs(d);

      if (absD > 2.65) {
        slot.style.opacity = "0";
        slot.style.visibility = "hidden";
        slot.style.pointerEvents = "none";
        slot.style.zIndex = "1";
        continue;
      }

      const theta = d * stepAngle;
      const cosOffset = Math.cos(Math.min(Math.PI * 0.92, Math.abs(theta))) - 1;
      const x = Math.sin(theta * 0.86) * worldRadiusX;
      const z = cosOffset * maxZDepth;
      const y = 4 + cosOffset * arcLiftY;

      // Convex orbital tangent rotation (+sign makes outer flanks taper naturally back into depth)
      const rotY = Math.sign(d) * Math.min(44, Math.pow(absD, 0.86) * (isNarrow ? 24 : 26));
      const scale = Math.max(0.84, 1 - absD * 0.08);

      const opacity = absD <= 1.9 ? 1 : Math.max(0, 1 - (absD - 1.9) / 0.75);
      const depthVeil = Math.min(0.46, Math.pow(absD / 2.3, 1.2) * 0.42);
      const sheenX = 50 - d * 54;
      const sheenO = Math.max(0, 1 - absD * 0.65);
      const zIndex = Math.round(100 - absD * 20);

      slot.style.visibility = "visible";
      slot.style.pointerEvents = absD <= 2.2 ? "auto" : "none";
      slot.style.opacity = opacity.toFixed(3);
      slot.style.zIndex = String(zIndex);

      if (card) {
        card.style.setProperty("--depth-veil", absD < 0.01 ? "0" : depthVeil.toFixed(3));
        card.style.setProperty("--sheen-x", `${sheenX.toFixed(1)}%`);
        card.style.setProperty("--sheen-o", sheenO.toFixed(3));
      }

      // Single-layer perspective() preserves Safari backdrop-filter glass refraction
      if (absD < 0.003) {
        slot.style.transform = `translate3d(0px, ${y.toFixed(2)}px, 0px)`;
      } else {
        slot.style.transform = `perspective(${PERSPECTIVE_PX}px) translate3d(${x.toFixed(2)}px, ${y.toFixed(
          2
        )}px, ${z.toFixed(2)}px) rotateY(${rotY.toFixed(2)}deg) scale(${scale.toFixed(4)})`;
      }
    }
  }, []);

  const stopLoop = useCallback(() => {
    if (rafRef.current) {
      window.cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    setOrbitMoving(false);
  }, [setOrbitMoving]);

  const startLoop = useCallback(() => {
    if (rafRef.current) return;
    setOrbitMoving(true);
    lastFrameRef.current = performance.now();

    const step = (now: number) => {
      const dt = Math.min(0.036, Math.max(0.004, (now - lastFrameRef.current) / 1000));
      lastFrameRef.current = now;

      const target = targetRef.current;
      if (target !== null) {
        const stiffness = 108;
        const damping = 19.6;
        const err = target - posRef.current;
        const acc = err * stiffness - velRef.current * damping;
        velRef.current += acc * dt;
        posRef.current += velRef.current * dt;

        if (Math.abs(err) < 0.0005 && Math.abs(velRef.current) < 0.001) {
          const count = nRef.current;
          posRef.current =
            count <= 2 ? clamp(Math.round(target), 0, Math.max(0, count - 1)) : normIdx(Math.round(target), count);
          velRef.current = 0;
          targetRef.current = null;
          paintSlots();
          rafRef.current = 0;
          setOrbitMoving(false);
          return;
        }
        paintSlots();
        rafRef.current = window.requestAnimationFrame(step);
        return;
      }

      rafRef.current = 0;
      setOrbitMoving(false);
    };

    rafRef.current = window.requestAnimationFrame(step);
  }, [paintSlots, setOrbitMoving]);

  const spinToIndex = useCallback(
    (targetIdx: number) => {
      const count = nRef.current;
      if (count <= 1) return;
      const wrapped = count <= 2 ? clamp(targetIdx, 0, count - 1) : normIdx(targetIdx, count);
      if (prefersReducedMotion()) {
        stopLoop();
        posRef.current = wrapped;
        velRef.current = 0;
        targetRef.current = null;
        paintSlots();
        return;
      }
      const delta = wrapDelta(wrapped, posRef.current, count);
      targetRef.current = posRef.current + delta;
      startLoop();
    },
    [paintSlots, startLoop, stopLoop]
  );

  const stepBy = useCallback(
    (delta: -1 | 1) => {
      const count = nRef.current;
      if (count <= 1) return;
      const base = targetRef.current !== null ? Math.round(targetRef.current) : activeIdxRef.current;
      const next = count <= 2 ? clamp(base + delta, 0, count - 1) : normIdx(base + delta, count);
      spinToIndex(next);
    },
    [spinToIndex]
  );

  // Sync orbital state when items array changes or a new search/filter resets the ring
  useLayoutEffect(() => {
    stopLoop();
    const isHardReset = lastResetSeqRef.current !== resetSeq;
    lastResetSeqRef.current = resetSeq;

    let nextIdx = 0;
    if (!isHardReset && centeredMemIdRef.current) {
      const found = items.findIndex((it) => it.mem_id === centeredMemIdRef.current);
      if (found >= 0) nextIdx = found;
    }
    nextIdx = Math.min(nextIdx, Math.max(0, items.length - 1));
    posRef.current = nextIdx;
    velRef.current = 0;
    targetRef.current = null;
    activeIdxRef.current = nextIdx;
    centeredMemIdRef.current = items[nextIdx]?.mem_id ?? null;
    setActiveIndex(nextIdx);
    onActiveToneRef.current?.(categoryTone(items[nextIdx]?.memory_type));
    paintSlots();
  }, [items, resetSeq, paintSlots, stopLoop]);

  // Synchronously position newly mounted virtualized window slots before browser paint
  useLayoutEffect(() => {
    paintSlots();
  }, [visibleCardIndices, paintSlots]);

  useLayoutEffect(() => {
    if (!followFocusRef.current) return;
    followFocusRef.current = false;
    if (document.activeElement === document.body || stageRef.current?.contains(document.activeElement)) {
      btnRefs.current.get(activeIndex)?.focus({ preventScroll: true });
    }
  }, [activeIndex]);

  // Repaint on stage resize
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    paintSlots();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => paintSlots());
    ro.observe(stage);
    return () => {
      ro.disconnect();
      stopLoop();
      window.clearTimeout(wheelTimerRef.current);
    };
  }, [paintSlots, stopLoop]);

  // Native horizontal trackpad wheel handler (never hijacks vertical document scroll)
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;

    const onWheel = (e: WheelEvent) => {
      const count = nRef.current;
      if (count <= 1) return;
      const absX = Math.abs(e.deltaX);
      const absY = Math.abs(e.deltaY);
      if (absX <= absY * 1.15 || absX < 1.5) return;

      e.preventDefault();
      stopLoop();
      setOrbitMoving(true);
      targetRef.current = null;

      const dx = e.deltaMode === 1 ? e.deltaX * 28 : e.deltaX;
      const stride = Math.max(280, (stage.clientWidth || 1100) * 0.34);
      const step = dx / stride;

      if (count <= 2) {
        posRef.current = clamp(posRef.current + step, -0.18, count - 1 + 0.18);
      } else {
        posRef.current += step;
      }
      velRef.current = step * 18;
      paintSlots();

      window.clearTimeout(wheelTimerRef.current);
      wheelTimerRef.current = window.setTimeout(() => {
        const c = nRef.current;
        if (c <= 1) return;
        const projected = posRef.current + clamp(velRef.current * 0.055, -0.35, 0.35);
        const snap = c <= 2 ? clamp(Math.round(projected), 0, c - 1) : Math.round(projected);
        targetRef.current = snap;
        velRef.current *= 0.35;
        if (prefersReducedMotion()) {
          posRef.current = c <= 2 ? snap : normIdx(snap, c);
          velRef.current = 0;
          targetRef.current = null;
          paintSlots();
          setOrbitMoving(false);
        } else {
          startLoop();
        }
      }, 115);
    };

    stage.addEventListener("wheel", onWheel, { passive: false });
    return () => {
      stage.removeEventListener("wheel", onWheel);
      window.clearTimeout(wheelTimerRef.current);
    };
  }, [paintSlots, startLoop, stopLoop, setOrbitMoving]);

  // Smoothly scroll ONLY the horizontal quick-index strip to keep active pill centered
  useEffect(() => {
    const strip = indexScrollRef.current;
    const pill = pillRefs.current.get(activeIndex);
    if (!strip || !pill) return;
    const targetLeft = pill.offsetLeft - strip.clientWidth / 2 + pill.offsetWidth / 2;
    strip.scrollTo({
      left: Math.max(0, targetLeft),
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
  }, [activeIndex, n]);

  function onPointerDown(e: PointerEvent<HTMLDivElement>) {
    if (e.button !== 0 || n <= 1) return;
    const el = e.target as HTMLElement | null;
    if (el?.closest("[data-no-drag='true']")) return;
    dragRef.current = {
      pointerId: e.pointerId,
      startX: e.clientX,
      lastX: e.clientX,
      lastTs: performance.now(),
      moved: false,
    };
  }

  function onPointerMove(e: PointerEvent<HTMLDivElement>) {
    const dr = dragRef.current;
    if (dr.pointerId !== e.pointerId) return;
    const dxTotal = e.clientX - dr.startX;
    if (!dr.moved && Math.abs(dxTotal) > 7) {
      dr.moved = true;
      suppressClickRef.current = true;
      setDragging(true);
      stopLoop();
      setOrbitMoving(true);
      targetRef.current = null;
      stageRef.current?.setPointerCapture?.(e.pointerId);
    }
    if (!dr.moved) return;

    const now = performance.now();
    const dt = Math.max(0.004, (now - dr.lastTs) / 1000);
    const dx = e.clientX - dr.lastX;
    const stride = Math.max(280, (stageRef.current?.clientWidth || 1100) * 0.36);
    const step = -dx / stride;

    if (n <= 2) {
      posRef.current = clamp(posRef.current + step, -0.22, n - 1 + 0.22);
    } else {
      posRef.current += step;
    }
    velRef.current = velRef.current * 0.45 + (step / dt) * 0.55;
    dr.lastX = e.clientX;
    dr.lastTs = now;
    paintSlots();
  }

  function finishDrag(e: PointerEvent<HTMLDivElement>) {
    const dr = dragRef.current;
    if (dr.pointerId !== e.pointerId) return;
    const wasMoved = dr.moved;
    dr.pointerId = null;
    dr.moved = false;
    if (!wasMoved) return;

    setDragging(false);
    if (stageRef.current?.hasPointerCapture?.(e.pointerId)) {
      stageRef.current.releasePointerCapture(e.pointerId);
    }

    const projected = posRef.current + clamp(velRef.current * 0.12, -1.6, 1.6);
    const snap = n <= 2 ? clamp(Math.round(projected), 0, n - 1) : Math.round(projected);
    targetRef.current = snap;
    if (prefersReducedMotion()) {
      posRef.current = n <= 2 ? snap : normIdx(snap, n);
      velRef.current = 0;
      targetRef.current = null;
      paintSlots();
      setOrbitMoving(false);
    } else {
      startLoop();
    }

    window.setTimeout(() => {
      suppressClickRef.current = false;
    }, 60);
  }

  function onStageKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (n <= 1) return;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      stepBy(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      stepBy(1);
    } else if (e.key === "Home") {
      e.preventDefault();
      spinToIndex(0);
    } else if (e.key === "End") {
      e.preventDefault();
      spinToIndex(n - 1);
    }
  }

  if (n === 0) return null;

  const activeTone = categoryTone(items[activeIndex]?.memory_type);

  return (
    <div className="mc-orbit-shell" data-tone={activeTone}>
      {/* Full-Bleed 100vw 3D Optical Observatory Stage */}
      <div
        ref={stageRef}
        role="region"
        aria-roledescription="carousel"
        aria-label={t(lang, "orbitRegionLabel")}
        data-dragging={dragging ? "true" : "false"}
        className="mc-orbit-stage"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={finishDrag}
        onPointerCancel={finishDrag}
        onKeyDown={onStageKeyDown}
      >
        {/* Sculpted 3D Perspective Rotating Orbital Floor + Grounded Contact Shadow */}
        <div className="mc-orbit-floor" aria-hidden="true">
          <div className="mc-orbit-floor-plane">
            <svg viewBox="0 0 800 800" fill="none" className="mc-orbit-floor-svg">
              <g ref={floorRotorRef} className="mc-orbit-floor-rotor">
                <circle cx="400" cy="400" r="372" stroke="currentColor" strokeOpacity="0.28" strokeWidth="1.35" />
                <circle
                  cx="400"
                  cy="400"
                  r="338"
                  stroke="var(--stage-prism)"
                  strokeOpacity="0.44"
                  strokeWidth="1.2"
                  strokeDasharray="5 9"
                />
                <circle cx="400" cy="400" r="292" stroke="currentColor" strokeOpacity="0.16" strokeWidth="1" />
                <circle cx="400" cy="400" r="224" stroke="currentColor" strokeOpacity="0.09" strokeWidth="1" />

                {floorTicks.map((tk, idx) => (
                  <line
                    key={idx}
                    x1={tk.x1}
                    y1={tk.y1}
                    x2={tk.x2}
                    y2={tk.y2}
                    stroke={tk.major ? "var(--stage-prism)" : "currentColor"}
                    strokeOpacity={tk.major ? "0.66" : "0.24"}
                    strokeWidth={tk.major ? "1.8" : "1.1"}
                  />
                ))}

                <circle cx="400" cy="28" r="4.5" fill="var(--stage-prism)" fillOpacity="0.58" />
                <circle cx="772" cy="400" r="4.5" fill="var(--stage-prism)" fillOpacity="0.58" />
                <circle cx="400" cy="772" r="4.5" fill="var(--stage-prism)" fillOpacity="0.58" />
                <circle cx="28" cy="400" r="4.5" fill="var(--stage-prism)" fillOpacity="0.58" />
              </g>
            </svg>
          </div>
          <div className="mc-orbit-contact-shadow" />
          <svg viewBox="0 0 88 22" fill="none" className="mc-orbit-focal-reticle" aria-hidden="true">
            <line x1="2" y1="11" x2="29" y2="11" stroke="var(--stage-prism)" strokeOpacity="0.34" strokeWidth="1" />
            <line x1="59" y1="11" x2="86" y2="11" stroke="var(--stage-prism)" strokeOpacity="0.34" strokeWidth="1" />
            <ellipse cx="44" cy="11" rx="12" ry="5.5" stroke="var(--stage-prism)" strokeOpacity="0.44" strokeWidth="1" />
            <polygon points="44,5 50,11 44,17 38,11" fill="var(--stage-prism)" fillOpacity="0.88" />
          </svg>
        </div>

        {/* Virtualized Floating Optical Crystal Glass Plates (max 7 mounted in DOM) */}
        <div className="mc-orbit-ring">
          {visibleCardIndices.map((idx) => {
            const item = items[idx];
            if (!item) return null;
            const d = wrapDelta(idx, activeIndex, n);
            const absD = Math.abs(d);
            const isCenter = idx === activeIndex;
            const isFocalGlass = absD <= 1;
            const isRearHidden = absD > 2;
            const isMorphSource = morphSourceId === item.mem_id;
            const isOpened = selectedId === item.mem_id;
            const tone = categoryTone(item.memory_type);
            const restoreRec = item.status === "retracted" ? restorableByMemId.get(item.mem_id) : undefined;
            const entities = item.entity_ids ?? [];
            const visibleEntities = entities.slice(0, 3);
            const extraEntities = entities.length - visibleEntities.length;
            const ordinal = String(idx + 1).padStart(2, "0");

            return (
              <div
                key={item.mem_id}
                ref={(el) => {
                  if (el) slotRefs.current.set(idx, el);
                  else slotRefs.current.delete(idx);
                }}
                data-center={isCenter ? "true" : "false"}
                data-focal={isFocalGlass ? "true" : "false"}
                aria-hidden={isRearHidden ? "true" : undefined}
                inert={isRearHidden}
                className="mc-orbit-slot"
              >
                <article
                  ref={(el) => {
                    if (el) cardRefs.current.set(idx, el);
                    else cardRefs.current.delete(idx);
                  }}
                  data-mem-id={item.mem_id}
                  data-tone={tone}
                  data-selected={isOpened ? "true" : "false"}
                  data-morph-source={isMorphSource ? "true" : "false"}
                  data-opened={isOpened ? "true" : "false"}
                  className="mc-orbit-card mc-memory-row"
                  onPointerMove={(e) => {
                    if (isCenter && e.pointerType === "mouse") {
                      updateSpecularPointer(cardRefs.current.get(idx) ?? null, e.clientX, e.clientY);
                    }
                  }}
                >
                  <div className="mc-orbit-prism-edge" aria-hidden="true" />
                  <div className="mc-orbit-sheen" aria-hidden="true" />
                  <div className="mc-orbit-glyph-wrap" aria-hidden="true">
                    <MemoryGlyph
                      memId={item.mem_id}
                      memoryType={item.memory_type}
                      entityCount={entities.length}
                      className="w-full h-full"
                    />
                  </div>

                  <button
                    ref={(el) => {
                      if (el) btnRefs.current.set(idx, el);
                      else btnRefs.current.delete(idx);
                    }}
                    type="button"
                    onClick={() => {
                      if (suppressClickRef.current) return;
                      if (!isCenter) {
                        spinToIndex(idx);
                        return;
                      }
                      onOpen(item, btnRefs.current.get(idx) ?? null);
                    }}
                    className="relative z-10 flex-1 min-h-0 flex flex-col justify-between text-left px-7 pt-6 pb-5 sm:px-8 sm:pt-7 sm:pb-6 gap-4 cursor-pointer focus-visible:outline-offset-[-3px]"
                  >
                    <div className="flex items-center justify-between gap-3 w-full">
                      <div className="flex items-center gap-2.5 min-w-0">
                        <span className="mc-prism-dot shrink-0" aria-hidden="true" />
                        {item.memory_type && (
                          <span className="text-[11px] font-mono font-medium tracking-[0.08em] uppercase text-[var(--fg-secondary)] truncate">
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

                      <div className="flex items-baseline gap-3 shrink-0">
                        <time className="text-[11px] font-mono text-[var(--fg-muted)] tabular-nums">
                          {item.doc_date}
                        </time>
                        <span className="mc-numeral text-[22px] opacity-40 leading-none select-none" aria-hidden="true">
                          {ordinal}
                        </span>
                      </div>
                    </div>

                    <div className="my-auto py-1 space-y-3 w-full min-w-0 pr-6 sm:pr-10">
                      {item.body_redacted ? (
                        <p className="text-[14px] italic text-[var(--fg-muted)] leading-relaxed py-2">
                          {t(lang, "retractedHidden")}
                        </p>
                      ) : (
                        <>
                          {item.title && (
                            <h3 className="mc-serif text-[23px] sm:text-[26px] font-medium tracking-[-0.022em] leading-[1.24] text-[var(--fg)] break-words line-clamp-2">
                              {item.title}
                            </h3>
                          )}
                          <p
                            className={`mc-orbit-fact text-[14px] sm:text-[14.5px] text-[var(--fg-secondary)] leading-[1.76] break-words ${
                              item.title ? "line-clamp-4" : "line-clamp-5"
                            }`}
                          >
                            {item.fact}
                          </p>
                        </>
                      )}
                    </div>

                    <div className="flex items-center justify-between gap-3 pt-3.5 border-t border-[var(--glass-hairline)] w-full">
                      <div className="flex flex-wrap items-center gap-1.5 min-w-0">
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

                      {isCenter && !restoreRec && (
                        <span className="inline-flex items-center gap-1 text-[12px] font-medium text-[var(--card-prism)] shrink-0">
                          <span className="hidden sm:inline">{t(lang, "orbitOpenAction")}</span>
                          <ArrowUpRight className="w-3.5 h-3.5" aria-hidden="true" />
                        </span>
                      )}
                    </div>
                  </button>

                  {restoreRec && isCenter && (
                    <div data-no-drag="true" className="relative z-10 px-7 pb-5 pt-0 flex justify-end">
                      <button
                        type="button"
                        className="mc-btn !py-1.5 !px-3 text-xs"
                        onClick={() => onRequestRestore(restoreRec)}
                      >
                        <RotateCcw className="w-3.5 h-3.5" aria-hidden="true" />
                        <span>{t(lang, "restoreBtn")}</span>
                      </button>
                    </div>
                  )}
                </article>
              </div>
            );
          })}
        </div>
      </div>

      {/* Bottom Anchored Observatory Control & Windowed Quick-Index Dock */}
      <div className="mc-orbit-dock max-w-[1140px] mx-auto w-full px-5 sm:px-8 space-y-2.5">
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <span className="text-[11.5px] text-[var(--fg-muted)] hidden md:inline truncate">
              {t(lang, "orbitHint")}
            </span>
            {onToggleConstellation && (
              <button
                type="button"
                className="mc-btn mc-btn-ghost !py-1 !px-2.5 text-[11px] bg-[var(--bg-glass)] border border-[var(--border)] hidden sm:inline-flex"
                onClick={onToggleConstellation}
              >
                {constellationPaused ? (
                  <Play className="w-3 h-3" aria-hidden="true" />
                ) : (
                  <Pause className="w-3 h-3" aria-hidden="true" />
                )}
                <span>{constellationPaused ? t(lang, "constellationPlay") : t(lang, "constellationPause")}</span>
              </button>
            )}
          </div>

          <div className="flex items-center gap-2 ml-auto">
            {n > 1 && (
              <>
                <button
                  type="button"
                  className="mc-btn !p-1.5"
                  aria-label={t(lang, "orbitPrev")}
                  disabled={n <= 2 && activeIndex === 0}
                  onClick={() => stepBy(-1)}
                >
                  <ChevronLeft className="w-4 h-4" aria-hidden="true" />
                </button>
                <span className="text-xs font-mono text-[var(--fg-secondary)] tabular-nums min-w-[54px] text-center">
                  {String(activeIndex + 1).padStart(2, "0")} / {String(n).padStart(2, "0")}
                </span>
                <button
                  type="button"
                  className="mc-btn !p-1.5"
                  aria-label={t(lang, "orbitNext")}
                  disabled={n <= 2 && activeIndex === n - 1}
                  onClick={() => stepBy(1)}
                >
                  <ChevronRight className="w-4 h-4" aria-hidden="true" />
                </button>
              </>
            )}
          </div>
        </div>

        {/* Horizontal Quick-Index Strip (zero backdrop-filter, windowed for large vaults) */}
        <div ref={indexScrollRef} className="mc-orbit-index-scroll" aria-label="Memory quick index">
          {visiblePillIndices.map((idx) => {
            const item = items[idx];
            if (!item) return null;
            const active = idx === activeIndex;
            const tone = categoryTone(item.memory_type);
            const label = item.body_redacted
              ? t(lang, "retractedBadge")
              : item.title || (item.fact ?? item.mem_id).slice(0, 28);
            return (
              <button
                key={item.mem_id}
                ref={(el) => {
                  if (el) pillRefs.current.set(idx, el);
                  else pillRefs.current.delete(idx);
                }}
                type="button"
                data-tone={tone}
                aria-current={active ? "true" : undefined}
                onClick={() => {
                  if (active) {
                    onOpen(item, btnRefs.current.get(idx) ?? null);
                  } else {
                    spinToIndex(idx);
                  }
                }}
                className="mc-orbit-index-pill"
              >
                <span className="mc-prism-dot-sm shrink-0" aria-hidden="true" />
                <span className="font-mono text-[10.5px] opacity-65 tabular-nums shrink-0">
                  {String(idx + 1).padStart(2, "0")}
                </span>
                <span className="truncate">{label}</span>
              </button>
            );
          })}
          {hasMore && onLoadMore && (
            <button
              type="button"
              disabled={loadingMore}
              onClick={onLoadMore}
              className="mc-orbit-index-pill font-medium text-[var(--accent)] border-[var(--accent-border)]"
            >
              {t(lang, "loadMore")}…
            </button>
          )}
        </div>
      </div>
    </div>
  );
});
