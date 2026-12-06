import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { changeLocale, locale, t, type Locale } from '../lib/locale';
import { saveUiPreferences } from '../runtime/composer.js';
import { runtimeRefs } from '../runtime/config.js';

const languages = [
  { value: 'zh-CN', name: '简体中文', short: '中文' },
  { value: 'en', name: 'English', short: 'EN' },
] as const;
const current = languages.find(language => language.value === locale)!;

export function LanguageMenu() {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const items = useRef<(HTMLButtonElement | null)[]>([]);
  const openingIndex = useRef(0);

  useEffect(() => {
    if (!open) return;
    items.current[openingIndex.current]?.focus();
    function dismiss(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener('pointerdown', dismiss);
    return () => document.removeEventListener('pointerdown', dismiss);
  }, [open]);

  function show(index: number) {
    openingIndex.current = index;
    setOpen(true);
  }

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  function choose(value: Locale) {
    close();
    if (value === locale) return;
    // Input events update the draft immediately and debounce the storage write.
    if (runtimeRefs.composerDraftSaveTimer !== null) saveUiPreferences();
    changeLocale(value);
  }

  function navigate(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key === 'Tab') {
      close();
      return;
    }
    const destinations: Record<string, number> = {
      ArrowDown: (index + 1) % languages.length,
      ArrowUp: (index + languages.length - 1) % languages.length,
      Home: 0,
      End: languages.length - 1,
    };
    const next = destinations[event.key];
    if (typeof next === 'number') {
      event.preventDefault();
      items.current[next]?.focus();
    }
  }

  return <div className="language-menu" ref={root} onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false);
  }}>
    <button ref={trigger} className="language-trigger" type="button" aria-haspopup="menu"
      aria-expanded={open} aria-controls={open ? 'language-options' : undefined} aria-label={t("界面语言：{0}", current.name)}
      onClick={() => open ? close() : show(languages.indexOf(current))}
      onKeyDown={event => {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault();
          show(event.key === 'ArrowDown' ? 0 : languages.length - 1);
        }
      }}>
      <svg className="app-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><ellipse cx="12" cy="12" rx="4" ry="9"/><path d="M3 12h18"/></svg>
      <span lang={current.value}>{current.short}</span>
      <svg className="app-icon language-chevron" viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4"/></svg>
    </button>
    {open && <div className="language-popover">
      <div className="language-menu-title" id="language-menu-title">{t("界面语言")}</div>
      <div role="menu" id="language-options" aria-labelledby="language-menu-title" aria-describedby="language-reload-note">
        {languages.map((language, index) => <button key={language.value} type="button"
          role="menuitemradio" aria-checked={language.value === locale} tabIndex={-1}
          ref={node => { items.current[index] = node; }} lang={language.value}
          onClick={() => choose(language.value)} onKeyDown={event => navigate(event, index)}>
          {language.name}
          {language.value === locale && <svg className="app-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg>}
        </button>)}
      </div>
      <p id="language-reload-note">{t("切换语言将重新加载工作台")}</p>
    </div>}
  </div>;
}
