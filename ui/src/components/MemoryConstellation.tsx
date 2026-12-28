import { memo, useEffect, useMemo, useRef, useState } from "react";
import { Pause, Play } from "lucide-react";
import { t } from "../i18n";
import type { Lang, MemoryItem, WorkingData } from "../types";
import { prefersReducedMotion } from "../utils/transitions";

interface EntityFacet {
  entity_id: string;
  count: number;
}

interface MemoryConstellationProps {
  lang: Lang;
  entities: EntityFacet[];
  items: MemoryItem[];
  workingItems: WorkingData["items"];
  activeEntity: string;
  pulseEntities: string[];
  pulseSeq: number;
  isEmpty: boolean;
  ambient?: boolean;
  paused?: boolean;
  onSelectEntity: (entityId: string) => void;
}

interface StarNode {
  id: string;
  count: number;
  baseAngle: number;
  ring: number;
  radius: number;
  phase: number;
  speed: number;
  depth: number;
  x: number;
  y: number;
  seed?: boolean;
}

interface DustDot {
  nx: number;
  ny: number;
  r: number;
  phase: number;
  depth: number;
}

interface RippleWave {
  x: number;
  y: number;
  start: number;
  maxRadius: number;
}

interface Palette {
  dark: boolean;
  ink: string;
  accent: string;
  muted: string;
}

function hashStr(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function readPalette(): Palette {
  if (typeof window === "undefined") {
    return { dark: false, ink: "#111815", accent: "#1b6656", muted: "#51615b" };
  }
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]')?.content ?? "light dark";
  const dark =
    meta === "dark" ||
    (meta !== "light" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches);
  const cs = getComputedStyle(document.documentElement);
  return {
    dark,
    ink: cs.getPropertyValue("--fg").trim() || (dark ? "#f3eee6" : "#111815"),
    accent: cs.getPropertyValue("--accent").trim() || (dark ? "#e3934b" : "#1b6656"),
    muted: cs.getPropertyValue("--fg-muted").trim() || (dark ? "#91877b" : "#51615b"),
  };
}

export const MemoryConstellation = memo(function MemoryConstellation({
  lang,
  entities,
  items,
  workingItems,
  activeEntity,
  pulseEntities,
  pulseSeq,
  isEmpty,
  ambient = false,
  paused: controlledPaused,
  onSelectEntity,
}: MemoryConstellationProps) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);

  const [localPaused, setLocalPaused] = useState<boolean>(() => prefersReducedMotion());
  const effectivePaused = controlledPaused !== undefined ? controlledPaused : localPaused;
  const [hovered, setHovered] = useState<{ id: string; count: number } | null>(null);

  const pausedRef = useRef(effectivePaused);
  pausedRef.current = effectivePaused;
  const ambientRef = useRef(ambient);
  ambientRef.current = ambient;
  const activeEntityRef = useRef(activeEntity);
  activeEntityRef.current = activeEntity;
  const onSelectRef = useRef(onSelectEntity);
  onSelectRef.current = onSelectEntity;

  const ripplesRef = useRef<RippleWave[]>([]);
  const pointerRef = useRef<{ x: number; y: number; active: boolean }>({ x: 0, y: 0, active: false });
  const hoveredIdRef = useRef<string | null>(null);
  const visibleRef = useRef(true);
  const paletteRef = useRef<Palette>(readPalette());

  const graph = useMemo(() => {
    const topEntities = entities.slice(0, 18);
    const stars: StarNode[] = [];
    const goldenAngle = 2.399963229728653;

    if (isEmpty || topEntities.length === 0) {
      for (let i = 0; i < 7; i++) {
        const angle = (i / 7) * Math.PI * 2 - Math.PI / 5;
        stars.push({
          id: `__seed_${i}`,
          count: 0,
          baseAngle: angle,
          ring: i % 2,
          radius: i % 2 === 0 ? 3.2 : 2.3,
          phase: i * 0.9,
          speed: 0.018 + (i % 3) * 0.005,
          depth: 0.55 + (i % 3) * 0.2,
          x: 0,
          y: 0,
          seed: true,
        });
      }
    } else {
      const maxCount = Math.max(1, topEntities[0].count);
      topEntities.forEach((ent, i) => {
        const h = hashStr(ent.entity_id);
        const angle = i * goldenAngle + (h - 0.5) * 0.36;
        const ring = i < 7 ? 0 : 1;
        const weight = Math.log2(ent.count + 1) / Math.log2(maxCount + 1);
        stars.push({
          id: ent.entity_id,
          count: ent.count,
          baseAngle: angle,
          ring,
          radius: ambient ? 1.8 + weight * 1.9 : 2.5 + weight * 2.9,
          phase: h * Math.PI * 2,
          speed: (0.012 + h * 0.01) * (i % 2 === 0 ? 1 : -1),
          depth: 0.45 + h * 0.55,
          x: 0,
          y: 0,
        });
      });
    }

    const indexById = new Map(stars.map((s, idx) => [s.id, idx]));
    const edgeWeights = new Map<string, number>();

    const addEdge = (a: string, b: string, weight: number) => {
      const ia = indexById.get(a);
      const ib = indexById.get(b);
      if (ia === undefined || ib === undefined || ia === ib) return;
      const key = ia < ib ? `${ia}|${ib}` : `${ib}|${ia}`;
      edgeWeights.set(key, (edgeWeights.get(key) ?? 0) + weight);
    };

    for (const item of items) {
      const eids = item.entity_ids ?? [];
      for (let i = 0; i < eids.length; i++) {
        for (let j = i + 1; j < eids.length; j++) {
          addEdge(eids[i], eids[j], 1);
        }
      }
    }
    for (const w of workingItems) {
      const eids = w.entity_ids ?? [];
      for (let i = 0; i < eids.length; i++) {
        for (let j = i + 1; j < eids.length; j++) {
          addEdge(eids[i], eids[j], 1.5);
        }
      }
    }

    const edges: [number, number, number][] = [];
    for (const [key, weight] of edgeWeights.entries()) {
      const [a, b] = key.split("|").map(Number);
      edges.push([a, b, Math.min(1, 0.35 + weight * 0.2)]);
    }

    if (stars.length >= 3 && edges.length < Math.min(8, stars.length)) {
      for (let i = 0; i < stars.length; i++) {
        const next = (i + 1) % stars.length;
        const key = i < next ? `${i}|${next}` : `${next}|${i}`;
        if (!edgeWeights.has(key)) {
          edges.push([i, next, 0.22]);
        }
      }
    }

    const dustCount = isEmpty ? 16 : ambient ? 26 : Math.min(28, 12 + Math.floor(items.length / 2));
    const dust: DustDot[] = [];
    for (let i = 0; i < dustCount; i++) {
      const h1 = hashStr(`dust-x-${i}-${items.length}`);
      const h2 = hashStr(`dust-y-${i}-${entities.length}`);
      dust.push({
        nx: 0.04 + h1 * 0.92,
        ny: 0.05 + h2 * 0.9,
        r: 0.85 + (i % 3) * 0.42,
        phase: h1 * Math.PI * 2,
        depth: 0.25 + h2 * 0.45,
      });
    }

    return { stars, edges, dust };
  }, [entities, items, workingItems, isEmpty, ambient]);

  const graphRef = useRef(graph);
  graphRef.current = graph;

  useEffect(() => {
    if (pulseSeq <= 0) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const now = performance.now();
    const { stars } = graphRef.current;
    const matched = pulseEntities.length > 0 ? stars.filter((s) => !s.seed && pulseEntities.includes(s.id)) : [];
    if (matched.length > 0) {
      for (const s of matched) {
        ripplesRef.current.push({ x: s.x, y: s.y, start: now, maxRadius: 72 });
      }
    } else {
      const rect = canvas.getBoundingClientRect();
      ripplesRef.current.push({ x: rect.width / 2, y: rect.height * 0.52, start: now, maxRadius: 210 });
    }
  }, [pulseSeq, pulseEntities]);

  useEffect(() => {
    const refreshPalette = () => {
      paletteRef.current = readPalette();
    };
    refreshPalette();
    const meta = document.querySelector('meta[name="color-scheme"]');
    const mo = meta ? new MutationObserver(refreshPalette) : null;
    if (meta && mo) mo.observe(meta, { attributes: true, attributeFilter: ["content"] });
    const mq = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: dark)") : null;
    mq?.addEventListener?.("change", refreshPalette);
    return () => {
      mo?.disconnect();
      mq?.removeEventListener?.("change", refreshPalette);
    };
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    const wrap = wrapRef.current;
    if (!canvas || !wrap) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let width = 0;
    let height = 0;
    let dpr = 1;
    let rafId = 0;
    let simTime = 0;
    let lastTs = performance.now();
    let lastDrawTs = 0;
    let scrolling = false;
    let scrollTimer = 0;

    const resize = () => {
      const rect = wrap.getBoundingClientRect();
      width = Math.max(1, ambientRef.current ? Math.min(rect.width, window.innerWidth || rect.width) : rect.width);
      height = Math.max(1, ambientRef.current ? Math.min(rect.height, window.innerHeight || rect.height) : rect.height);
      // Ambient background stars look identically dreamy at 1x DPR while cutting GPU pixel fill 4x
      dpr = ambientRef.current ? 1 : Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };
    resize();

    const onScroll = () => {
      if (!ambientRef.current) return;
      scrolling = true;
      window.clearTimeout(scrollTimer);
      scrollTimer = window.setTimeout(() => {
        scrolling = false;
      }, 180);
    };
    if (ambientRef.current) {
      window.addEventListener("scroll", onScroll, { passive: true });
    }

    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(resize) : null;
    ro?.observe(wrap);

    const io =
      typeof IntersectionObserver !== "undefined"
        ? new IntersectionObserver((entries) => {
            visibleRef.current = entries[0]?.isIntersecting ?? true;
          })
        : null;
    io?.observe(wrap);

    const layoutStars = (timeSec: number) => {
      const { stars } = graphRef.current;
      const isAmb = ambientRef.current;
      const cx = width * 0.5;
      const cy = height * (isAmb ? 0.5 : 0.48);
      // Wide peripheral halo keeps center crystal glass plate visually serene and crisp
      const minRx = Math.min(width * (isAmb ? 0.36 : 0.34), isAmb ? 440 : 310);
      const minRy = Math.min(height * (isAmb ? 0.30 : 0.28), isAmb ? 230 : 170);
      const outerRx = Math.min(width * 0.48, isAmb ? 680 : 560);
      const outerRy = Math.min(height * 0.44, isAmb ? 350 : 290);

      const pxOffset = pointerRef.current.active ? (pointerRef.current.x - cx) / Math.max(width, 1) : 0;
      const pyOffset = pointerRef.current.active ? (pointerRef.current.y - cy) / Math.max(height, 1) : 0;

      for (const s of stars) {
        const theta = s.baseAngle + timeSec * s.speed;
        const tRing = s.ring === 0 ? 0.36 : 0.9;
        const rx = minRx + (outerRx - minRx) * tRing + Math.sin(timeSec * 0.42 + s.phase) * 14;
        const ry = minRy + (outerRy - minRy) * tRing + Math.cos(timeSec * 0.36 + s.phase) * 10;
        const rawX = cx + Math.cos(theta) * rx + pxOffset * 20 * s.depth;
        const rawY = cy + Math.sin(theta) * ry + pyOffset * 16 * s.depth;
        s.x = Math.max(24, Math.min(width - 24, rawX));
        s.y = Math.max(24, Math.min(height - 24, rawY));
      }
    };

    const draw = (now: number) => {
      const dt = Math.min(0.05, (now - lastTs) / 1000);
      lastTs = now;
      if (!pausedRef.current) {
        simTime += dt;
      }

      layoutStars(simTime);
      const pal = paletteRef.current;
      const isAmb = ambientRef.current;
      const { stars, edges, dust } = graphRef.current;
      const hoveredId = hoveredIdRef.current;
      const activeId = activeEntityRef.current;

      ctx.clearRect(0, 0, width, height);

      const cx = width * 0.5;
      const cy = height * (isAmb ? 0.5 : 0.48);
      const pxOffset = pointerRef.current.active ? (pointerRef.current.x - cx) / Math.max(width, 1) : 0;
      const pyOffset = pointerRef.current.active ? (pointerRef.current.y - cy) / Math.max(height, 1) : 0;

      // Subtle architectural orbital guide rings
      ctx.save();
      ctx.strokeStyle = pal.dark
        ? `rgba(243, 238, 230, ${isAmb ? 0.032 : 0.045})`
        : `rgba(17, 28, 24, ${isAmb ? 0.045 : 0.055})`;
      ctx.lineWidth = 1;
      for (const scale of [0.72, 1.0]) {
        ctx.beginPath();
        ctx.ellipse(
          cx,
          cy,
          Math.min(width * 0.47, isAmb ? 640 : 530) * scale,
          Math.min(height * 0.42, isAmb ? 330 : 275) * scale,
          0,
          0,
          Math.PI * 2
        );
        ctx.stroke();
      }
      ctx.restore();

      // Ambient micro-dust
      for (const d of dust) {
        const dx = d.nx * width + pxOffset * 12 * d.depth;
        const dy = d.ny * height + pyOffset * 10 * d.depth;
        const twinkle = (isAmb ? 0.18 : 0.22) + 0.14 * Math.sin(simTime * 0.85 + d.phase);
        ctx.fillStyle = pal.dark
          ? `rgba(243, 238, 230, ${twinkle.toFixed(3)})`
          : `rgba(17, 28, 24, ${(twinkle * 0.5).toFixed(3)})`;
        ctx.beginPath();
        ctx.arc(dx, dy, d.r, 0, Math.PI * 2);
        ctx.fill();
      }

      const connectedIndices = new Set<number>();
      let hoveredIdx = -1;
      if (hoveredId && !isAmb) {
        hoveredIdx = stars.findIndex((s) => s.id === hoveredId);
        if (hoveredIdx >= 0) {
          connectedIndices.add(hoveredIdx);
          for (const [a, b] of edges) {
            if (a === hoveredIdx) connectedIndices.add(b);
            if (b === hoveredIdx) connectedIndices.add(a);
          }
        }
      }

      // Silk hairline constellation chords
      for (const [a, b, w] of edges) {
        const sa = stars[a];
        const sb = stars[b];
        if (!sa || !sb) continue;
        const touchesHover = hoveredIdx >= 0 && (a === hoveredIdx || b === hoveredIdx);
        const touchesActive = activeId && (sa.id === activeId || sb.id === activeId);
        let alpha = (pal.dark ? (isAmb ? 0.08 : 0.13) : isAmb ? 0.085 : 0.12) * w;
        if (hoveredIdx >= 0) {
          alpha = touchesHover ? (pal.dark ? 0.5 : 0.45) : alpha * 0.35;
        } else if (touchesActive) {
          alpha = pal.dark ? 0.34 : 0.30;
        }

        ctx.strokeStyle =
          touchesHover || touchesActive
            ? pal.dark
              ? `rgba(227, 147, 75, ${alpha.toFixed(3)})`
              : `rgba(27, 102, 86, ${alpha.toFixed(3)})`
            : pal.dark
            ? `rgba(243, 238, 230, ${alpha.toFixed(3)})`
            : `rgba(17, 28, 24, ${alpha.toFixed(3)})`;
        ctx.lineWidth = touchesHover ? 1.25 : 0.8;
        ctx.beginPath();
        ctx.moveTo(sa.x, sa.y);
        ctx.lineTo(sb.x, sb.y);
        ctx.stroke();
      }

      // Soft central clearing keeps focal crystal cards and typography crisp
      ctx.save();
      ctx.globalCompositeOperation = "destination-out";
      const clearRx = Math.min(width * (isAmb ? 0.38 : 0.34), isAmb ? 460 : 340);
      const clearRy = Math.min(height * (isAmb ? 0.34 : 0.27), isAmb ? 250 : 175);
      ctx.translate(cx, cy);
      ctx.scale(1, clearRy / Math.max(1, clearRx));
      const veil = ctx.createRadialGradient(0, 0, clearRx * 0.2, 0, 0, clearRx);
      veil.addColorStop(0, "rgba(0, 0, 0, 0.92)");
      veil.addColorStop(0.66, "rgba(0, 0, 0, 0.52)");
      veil.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = veil;
      ctx.beginPath();
      ctx.arc(0, 0, clearRx, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();

      // Resonance ripples
      const activeRipples: RippleWave[] = [];
      for (const rp of ripplesRef.current) {
        const age = (now - rp.start) / 760;
        if (age >= 1) continue;
        activeRipples.push(rp);
        const eased = 1 - Math.pow(1 - age, 3);
        const r = 8 + eased * rp.maxRadius;
        const alpha = (1 - age) * (pal.dark ? 0.44 : 0.34);
        ctx.strokeStyle = pal.dark
          ? `rgba(227, 147, 75, ${alpha.toFixed(3)})`
          : `rgba(27, 102, 86, ${alpha.toFixed(3)})`;
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, r, 0, Math.PI * 2);
        ctx.stroke();
      }
      ripplesRef.current = activeRipples;

      // Entity starlight nodes
      for (let i = 0; i < stars.length; i++) {
        const s = stars[i];
        const isHover = hoveredIdx === i;
        const isActive = !s.seed && s.id === activeId;
        const dimmed = hoveredIdx >= 0 && !connectedIndices.has(i);
        const breath = 1 + 0.08 * Math.sin(simTime * 1.35 + s.phase);
        const coreR = s.radius * (isHover ? 1.32 : breath);

        if (s.seed) {
          ctx.strokeStyle = pal.dark ? "rgba(243, 238, 230, 0.24)" : "rgba(17, 28, 24, 0.22)";
          ctx.lineWidth = 1.1;
          ctx.beginPath();
          ctx.arc(s.x, s.y, coreR, 0, Math.PI * 2);
          ctx.stroke();
          continue;
        }

        const haloR = coreR * (isHover || isActive ? 4.4 : 2.8);
        const grad = ctx.createRadialGradient(s.x, s.y, coreR * 0.2, s.x, s.y, haloR);
        const highlight = isHover || isActive;
        if (highlight) {
          grad.addColorStop(0, pal.dark ? "rgba(227, 147, 75, 0.40)" : "rgba(27, 102, 86, 0.24)");
          grad.addColorStop(1, "rgba(0, 0, 0, 0)");
        } else {
          grad.addColorStop(0, pal.dark ? "rgba(243, 238, 230, 0.14)" : "rgba(27, 102, 86, 0.09)");
          grad.addColorStop(1, "rgba(0, 0, 0, 0)");
        }
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(s.x, s.y, haloR, 0, Math.PI * 2);
        ctx.fill();

        if (highlight) {
          ctx.strokeStyle = pal.dark ? "rgba(227, 147, 75, 0.56)" : "rgba(27, 102, 86, 0.46)";
          ctx.lineWidth = 1.1;
          ctx.beginPath();
          ctx.arc(s.x, s.y, coreR + 5.2, 0, Math.PI * 2);
          ctx.stroke();
        }

        ctx.globalAlpha = dimmed ? 0.24 : isAmb ? 0.65 : 1;
        if (pal.dark) {
          ctx.fillStyle = highlight ? pal.accent : "rgba(243, 238, 230, 0.84)";
          ctx.beginPath();
          ctx.arc(s.x, s.y, coreR, 0, Math.PI * 2);
          ctx.fill();
        } else {
          ctx.strokeStyle = highlight ? pal.accent : "rgba(27, 102, 86, 0.28)";
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.arc(s.x, s.y, coreR + 2.4, 0, Math.PI * 2);
          ctx.stroke();

          ctx.fillStyle = highlight ? pal.accent : "rgba(17, 28, 24, 0.68)";
          ctx.beginPath();
          ctx.arc(s.x, s.y, coreR, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.globalAlpha = 1;

        if (!isAmb && width >= 900 && i < 5 && !isHover && !dimmed) {
          ctx.font = '500 11px -apple-system, BlinkMacSystemFont, "SF Mono", ui-monospace, monospace';
          ctx.fillStyle = isActive
            ? pal.accent
            : pal.dark
            ? "rgba(243, 238, 230, 0.46)"
            : "rgba(17, 28, 24, 0.46)";
          ctx.textBaseline = "middle";
          ctx.fillText(s.id, s.x + coreR + 8, s.y);
        }
      }

      if (!isAmb && hoveredIdx >= 0 && tooltipRef.current) {
        const s = stars[hoveredIdx];
        const clampedX = Math.max(90, Math.min(width - 90, s.x));
        const clampedY = Math.max(46, s.y);
        tooltipRef.current.style.setProperty("--tip-x", `${clampedX.toFixed(1)}px`);
        tooltipRef.current.style.setProperty("--tip-y", `${clampedY.toFixed(1)}px`);
      }
    };

    const tick = (now: number) => {
      const isAmb = ambientRef.current;
      const hasRipples = ripplesRef.current.length > 0;
      const minInterval = isAmb && !hasRipples ? 62 : 16; // ~16fps glacial drift behind glass; 60fps for interactive/ripples
      if (visibleRef.current && !document.hidden && !scrolling && (!pausedRef.current || hasRipples)) {
        if (now - lastDrawTs >= minInterval) {
          lastDrawTs = now;
          draw(now);
        }
      } else {
        lastTs = now;
      }
      rafId = window.requestAnimationFrame(tick);
    };

    draw(performance.now());
    rafId = window.requestAnimationFrame(tick);

    const findNearestStar = (x: number, y: number): StarNode | null => {
      let best: StarNode | null = null;
      let bestDist = 26;
      for (const s of graphRef.current.stars) {
        if (s.seed) continue;
        const d = Math.hypot(s.x - x, s.y - y);
        if (d < bestDist) {
          bestDist = d;
          best = s;
        }
      }
      return best;
    };

    const onPointerMove = (e: PointerEvent) => {
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      pointerRef.current = { x, y, active: true };
      if (ambientRef.current) return;
      const hit = findNearestStar(x, y);
      const nextId = hit?.id ?? null;
      if (nextId !== hoveredIdRef.current) {
        hoveredIdRef.current = nextId;
        setHovered(hit ? { id: hit.id, count: hit.count } : null);
      }
    };

    const onPointerLeave = () => {
      pointerRef.current.active = false;
      hoveredIdRef.current = null;
      setHovered(null);
    };

    const onClick = (e: MouseEvent) => {
      if (ambientRef.current) return;
      const rect = canvas.getBoundingClientRect();
      const hit = findNearestStar(e.clientX - rect.left, e.clientY - rect.top);
      if (hit) {
        ripplesRef.current.push({ x: hit.x, y: hit.y, start: performance.now(), maxRadius: 88 });
        onSelectRef.current(hit.id);
      }
    };

    if (!ambient) {
      canvas.addEventListener("pointermove", onPointerMove);
      canvas.addEventListener("pointerleave", onPointerLeave);
      canvas.addEventListener("click", onClick);
    }

    return () => {
      window.cancelAnimationFrame(rafId);
      window.clearTimeout(scrollTimer);
      if (ambientRef.current) {
        window.removeEventListener("scroll", onScroll);
      }
      ro?.disconnect();
      io?.disconnect();
      if (!ambient) {
        canvas.removeEventListener("pointermove", onPointerMove);
        canvas.removeEventListener("pointerleave", onPointerLeave);
        canvas.removeEventListener("click", onClick);
      }
    };
  }, [ambient]);

  return (
    <div ref={wrapRef} className={ambient ? "mc-constellation-ambient" : "mc-constellation-wrap"}>
      <canvas
        ref={canvasRef}
        className="mc-constellation-canvas"
        data-hovering={!ambient && hovered ? "true" : "false"}
        aria-hidden="true"
      />

      {!ambient && (
        <>
          <div
            ref={tooltipRef}
            className="mc-star-tooltip"
            data-visible={hovered ? "true" : "false"}
            aria-hidden="true"
          >
            {hovered && (
              <div className="flex items-center gap-2 text-xs">
                <span className="font-mono font-medium text-[var(--fg)]">{hovered.id}</span>
                <span className="text-[var(--fg-muted)] tabular-nums">
                  {hovered.count} {t(lang, "constellationCountUnit")}
                </span>
              </div>
            )}
          </div>

          <div className="absolute right-5 bottom-4 z-10 hidden sm:flex items-center gap-2">
            {!isEmpty && entities.length > 0 && (
              <span className="text-[11px] text-[var(--fg-muted)] hidden md:inline select-none">
                {t(lang, "constellationHint")}
              </span>
            )}
            <button
              type="button"
              className="mc-btn mc-btn-ghost !py-1 !px-2.5 text-[11px] bg-[var(--bg-glass)] border border-[var(--border)]"
              onClick={() => setLocalPaused((v) => !v)}
            >
              {effectivePaused ? (
                <Play className="w-3 h-3" aria-hidden="true" />
              ) : (
                <Pause className="w-3 h-3" aria-hidden="true" />
              )}
              <span>{effectivePaused ? t(lang, "constellationPlay") : t(lang, "constellationPause")}</span>
            </button>
          </div>
        </>
      )}
    </div>
  );
});
