import { useSyncExternalStore } from "react";

export type Locale = "en" | "zh";
const storageKey = "zrent:language";
const listeners = new Set<() => void>();
const english = (en: string, _zh: string) => en;
const chinese = (_en: string, zh: string) => zh;

function storedLocale(): Locale {
  try { return localStorage.getItem(storageKey) === "zh" ? "zh" : "en"; }
  catch { return "en"; }
}

let current = storedLocale();
function applyLocale(locale: Locale) {
  current = locale;
  document.documentElement.lang = locale === "en" ? "en" : "zh-CN";
  listeners.forEach(notify => notify());
}
applyLocale(current);
window.addEventListener("storage", event => {
  if (event.key === storageKey || event.key === null) applyLocale(storedLocale());
});

export function setLocale(locale: Locale) {
  try { localStorage.setItem(storageKey, locale); } catch { /* Keep this tab usable. */ }
  applyLocale(locale);
}

function subscribe(callback: () => void) {
  listeners.add(callback);
  return () => { listeners.delete(callback); };
}

export function text(en: string, zh: string): string {
  return current === "en" ? en : zh;
}

export function getLocale(): Locale {
  return current;
}

export function useLocale() {
  const locale = useSyncExternalStore(subscribe, getLocale);
  return { locale, t: locale === "en" ? english : chinese };
}
