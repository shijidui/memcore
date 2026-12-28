import { type PointerEvent, type ReactNode, useCallback, useEffect, useId, useRef } from "react";
import { X } from "lucide-react";

interface ModalDialogProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
}

let cachedDisplayTransition: boolean | undefined;

function canTransitionDisplay(): boolean {
  if (cachedDisplayTransition !== undefined) return cachedDisplayTransition;
  if (typeof window === "undefined" || !window.CSS?.supports?.("transition-behavior", "allow-discrete") || !document.body) {
    return false;
  }
  const probe = document.createElement("div");
  probe.className = "mc-probe-display";
  document.body.appendChild(probe);
  window.getComputedStyle(probe).display;
  probe.setAttribute("data-hide", "1");
  cachedDisplayTransition = window.getComputedStyle(probe).display === "block";
  probe.remove();
  return cachedDisplayTransition;
}

function supportsTopLayerExit(): boolean {
  return Boolean(typeof window !== "undefined" && window.CSS?.supports?.("overlay", "auto") && canTransitionDisplay());
}

function isOutsideRect(e: PointerEvent<HTMLDialogElement>, el: HTMLDialogElement): boolean {
  const rect = el.getBoundingClientRect();
  return e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom;
}

export function ModalDialog({ open, title, onClose, children }: ModalDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const pressedOutsideRef = useRef(false);
  const headingId = useId();

  const animateClose = useCallback(async (el: HTMLDialogElement) => {
    if (!el.open) return;
    if (!supportsTopLayerExit()) {
      el.setAttribute("data-closing", "");
      const anims = typeof el.getAnimations === "function" ? el.getAnimations({ subtree: true }) : [];
      if (anims.length > 0) {
        await Promise.race([
          Promise.allSettled(anims.map((a) => a.finished)),
          new Promise((r) => window.setTimeout(r, 320)),
        ]);
      }
      if (!el.hasAttribute("data-closing")) return;
      el.removeAttribute("data-closing");
    }
    el.returnValue = "";
    if (el.open) el.close();
  }, []);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open) {
      el.removeAttribute("data-closing");
      if (!el.open) {
        el.returnValue = "";
        el.showModal();
      }
      // Deterministic initial focus synchronously right after showModal() (zero rAF focus flash)
      const target = el.querySelector<HTMLElement>(
        "[data-initial-focus='true']:not([disabled]), [autofocus]:not([disabled])"
      );
      target?.focus();
    } else if (el.open) {
      void animateClose(el);
    }
  }, [open, animateClose]);

  return (
    <dialog
      ref={ref}
      className="mc-dialog"
      aria-labelledby={headingId}
      onPointerDown={(e) => {
        const el = ref.current;
        pressedOutsideRef.current = Boolean(el && isOutsideRect(e, el));
      }}
      onPointerUp={(e) => {
        const el = ref.current;
        const wasOutside = pressedOutsideRef.current;
        pressedOutsideRef.current = false;
        if (wasOutside && el && isOutsideRect(e, el)) {
          void animateClose(el);
        }
      }}
      onClose={() => {
        const el = ref.current;
        if (el) {
          el.removeAttribute("data-closing");
          el.returnValue = "";
        }
        onClose();
      }}
      onCancel={(e) => {
        e.preventDefault();
        const el = ref.current;
        if (el) void animateClose(el);
      }}
    >
      <div className="px-6 py-4 border-b border-[var(--border)] flex items-center justify-between gap-3">
        <h1 id={headingId} className="mc-serif text-[18px] font-medium tracking-[-0.015em] text-[var(--fg)] m-0">
          {title}
        </h1>
        <button
          type="button"
          className="mc-btn mc-btn-ghost !p-1.5"
          aria-label="Close"
          onClick={() => {
            const el = ref.current;
            if (el) void animateClose(el);
          }}
        >
          <X className="w-4 h-4" aria-hidden="true" />
        </button>
      </div>
      <div className="p-6">{children}</div>
    </dialog>
  );
}
