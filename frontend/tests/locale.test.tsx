import { fireEvent, render, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import english from '../src/locales/en.json';

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.removeItem('cogent.locale');
  vi.resetModules();
});

it('defaults to Chinese and remembers a language selection at the same route', async () => {
  localStorage.setItem('cogent.locale', 'unsupported');
  const location = { href: 'https://example.test/?session=s#models', reload: vi.fn(), replace: vi.fn() };
  vi.stubGlobal('window', { location });
  const { locale, changeLocale, readLocale } = await import('../src/lib/locale');
  expect(locale).toBe('zh-CN');
  changeLocale('en');
  expect(location.reload).toHaveBeenCalledOnce();
  expect(readLocale()).toBe('en');
});

it('retains the session and view in the URL when storage is blocked', async () => {
  vi.stubGlobal('localStorage', { getItem() { throw new Error(); }, setItem() { throw new Error(); } });
  const location = { href: 'https://example.test/?session=s#activity', replace: vi.fn() };
  vi.stubGlobal('window', { location });
  const { readLocale, changeLocale } = await import('../src/lib/locale');
  expect(readLocale()).toBe('zh-CN');
  changeLocale('en');
  location.href = location.replace.mock.calls[0][0];
  expect(location.href).toBe('https://example.test/?session=s&lang=en#activity');
  expect(readLocale()).toBe('en');
});

it('renders the English shell and controller labels while preserving user data', async () => {
  localStorage.setItem('cogent.locale', 'en');
  const { Workbench } = await import('../src/app/Workbench');
  const { humanizeStatus } = await import('../src/runtime/feedback.js');
  const { resetChatView } = await import('../src/runtime/sessions.js');
  const { sessionTitle, t } = await import('../src/lib/locale');
  const { container, getByRole, queryByRole } = render(<Workbench />);
  const trigger = getByRole('button', { name: 'Interface language: English' });
  fireEvent.click(trigger);
  const menu = within(getByRole('menu', { name: 'Interface language' }));
  const selected = menu.getByRole('menuitemradio', { name: 'English', checked: true });
  const chinese = menu.getByRole('menuitemradio', { name: '简体中文', checked: false });
  expect(document.activeElement).toBe(selected);
  fireEvent.keyDown(selected, { key: 'ArrowUp' });
  expect(document.activeElement).toBe(chinese);
  fireEvent.keyDown(chinese, { key: 'Escape' });
  expect(queryByRole('menu')).toBeNull();
  expect(document.activeElement).toBe(trigger);
  fireEvent.click(trigger);
  fireEvent.pointerDown(document.body);
  expect(queryByRole('menu')).toBeNull();
  expect([...container.querySelectorAll('[data-view-panel]')].map(panel => panel.querySelector('h1')?.textContent))
    .toEqual(['New task', 'Knowledge', 'Memory workbench', 'Model management', 'Tenants & MaaS', 'Tools', 'Sessions', 'Trace audit', 'Activity']);
  resetChatView();
  expect(container.querySelector('.prompt-card')?.getAttribute('data-prompt')).toMatch(/^Explain this project/);
  expect(humanizeStatus('waiting_approval')).toBe('Awaiting approval');
  expect(sessionTitle({title: '新会话', title_source: 'manual'})).toBe('新会话');
  expect(sessionTitle({title: '新会话', title_source: 'default'})).toBe('New session');
  expect(t('路径：{0}', '项目/{0}.py')).toBe('Path: 项目/{0}.py');
});

it('keeps all interpolation arguments in every English message', () => {
  for (const [source, translation] of Object.entries(english)) {
    expect(translation.trim(), source).not.toBe('');
    expect(translation.match(/\{\d+\}/g)?.sort(), source).toEqual(source.match(/\{\d+\}/g)?.sort());
  }
});
