import english from '../locales/en.json';

export type Locale = 'zh-CN' | 'en';
const localeKey = 'cogent.locale';

export function readLocale(): Locale {
  try {
    const requested = new URL(window.location.href).searchParams.get('lang');
    if (requested === 'en' || requested === 'zh-CN') return requested;
    if (localStorage.getItem(localeKey) === 'en') return 'en';
  } catch { /* Chinese is the default when preferences are unavailable. */ }
  return 'zh-CN';
}

// Both React and imperative controllers initialize labels when their modules load.
export const locale = readLocale();

export function changeLocale(next: Locale) {
  if (next === locale) return;
  const url = new URL(window.location.href);
  try {
    localStorage.setItem(localeKey, next);
    url.searchParams.delete('lang');
  } catch {
    url.searchParams.set('lang', next);
  }
  if (url.href === window.location.href) window.location.reload();
  else window.location.replace(url.href);
}

// Substitutions are applied once, so user content containing "{0}" stays literal.
export function t(message: keyof typeof english, ...values: unknown[]): string {
  const label = locale === 'en' ? english[message] : message;
  return values.length ? label.replace(/\{(\d+)\}/g, (_, index) => String(values[Number(index)])) : label;
}

// Only use this for backend-owned UI metadata, such as built-in command help.
export function translateBuiltin(message: string): string {
  return Object.hasOwn(english, message) ? t(message as keyof typeof english) : message;
}

export function sessionTitle(session?: { title?: string; title_source?: string } | null) {
  return session?.title_source === 'default' ? t("新会话") : session?.title;
}
