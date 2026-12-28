import { flushSync } from "react-dom";

type ViewTransitionLike = {
  finished: Promise<void>;
  ready: Promise<void>;
  updateCallbackDone: Promise<void>;
};

type DocumentWithVT = Document & {
  startViewTransition?: (cb: () => void) => ViewTransitionLike;
};

export function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return false;
  }
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/**
 * Progressive-enhancement wrapper around native document.startViewTransition().
 * Runs update synchronously via flushSync inside the transition callback so
 * React commits DOM snapshots cleanly, and falls back gracefully when unsupported
 * or when reduced motion is preferred.
 */
export function runViewTransition(update: () => void): Promise<void> {
  if (typeof document === "undefined") {
    update();
    return Promise.resolve();
  }
  const doc = document as DocumentWithVT;
  if (!doc.startViewTransition || prefersReducedMotion()) {
    update();
    return Promise.resolve();
  }
  try {
    const vt = doc.startViewTransition(() => {
      flushSync(update);
    });
    return vt.finished.catch(() => undefined);
  } catch {
    update();
    return Promise.resolve();
  }
}

/**
 * CSP-compliant pointer specular tracking (uses single CSSOM setProperty calls, never cssText).
 */
export function updateSpecularPointer(el: HTMLElement | null, clientX: number, clientY: number): void {
  if (!el || prefersReducedMotion()) return;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return;
  const x = clientX - rect.left;
  const y = clientY - rect.top;
  el.style.setProperty("--mx", `${x.toFixed(1)}px`);
  el.style.setProperty("--my", `${y.toFixed(1)}px`);
}
