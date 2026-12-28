import type { ThemeMode } from "./types";

const THEME_KEY = "memcore_theme";

export function loadTheme(): ThemeMode {
  try {
    const val = localStorage.getItem(THEME_KEY);
    if (val === "light" || val === "dark") return val;
  } catch {
    // Ignore restricted storage
  }
  return "system";
}

export function applyTheme(mode: ThemeMode, persist = true): void {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  const content = mode === "system" ? "light dark" : mode;
  if (meta) {
    meta.content = content;
  }
  if (!persist) return;
  try {
    if (mode === "system") {
      localStorage.removeItem(THEME_KEY);
    } else {
      localStorage.setItem(THEME_KEY, mode);
    }
  } catch {
    // Ignore restricted storage
  }
}

export function subscribeThemeStorage(onChange: (mode: ThemeMode) => void): () => void {
  const handler = (event: StorageEvent) => {
    if (event.key === THEME_KEY || event.key === null) {
      const next = loadTheme();
      applyTheme(next, false);
      onChange(next);
    }
  };
  window.addEventListener("storage", handler);
  return () => window.removeEventListener("storage", handler);
}
