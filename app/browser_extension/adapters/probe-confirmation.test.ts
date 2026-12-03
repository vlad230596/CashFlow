import { afterEach, describe, expect, it, vi } from 'vitest';
import { findBank } from '../banks/registry';
import { pageMatches, probeBank } from './probe-client';
import type { CashbackCategory, PageProbe } from './types';

const selectUrl = 'https://online.sberbank.ru/app/loyalty/main/categories/select';
const savedUrl = 'https://online.sberbank.ru/app/loyalty/main/categories';
const fast = { loadTimeoutMs: 200, pollMs: 5 };

const category = (name: string, flags: Partial<CashbackCategory> = {}): CashbackCategory => ({
  type: 'standard', name, percent: 5, percentLabel: '5%', subtitle: null, description: null,
  iconUrl: null, iconBackgroundColor: null, selected: false, group: null, expiresInLabel: null, ...flags,
});

const probe = (url: string, categories: CashbackCategory[]): PageProbe => ({
  bankId: 'sber', title: 'СберБанк Онлайн', url, readyState: 'complete',
  authenticationStatus: categories.length ? 'authenticated' : 'unknown',
  selection: { isLocked: null, selectedCount: 0, visibleCount: categories.length, maxSelectable: null, totalOptions: null, groups: [] },
  categories,
  capture: { mode: 'thorough', stable: true, waitedMs: 50, reads: 2, advances: 0 },
});

type StubTab = { id: number; url: string; status?: string };

function stub(tabs: StubTab[], pages: Record<string, PageProbe>) {
  let nextId = 100;
  const create = vi.fn(async ({ url }: { url: string }) => {
    const tab = { id: nextId++, url, status: 'complete' };
    tabs.push(tab);
    return tab;
  });
  const remove = vi.fn(async (ids: number[]) => {
    for (const id of ids) tabs.splice(tabs.findIndex((tab) => tab.id === id), 1);
  });
  const reload = vi.fn(async () => undefined);
  vi.stubGlobal('browser', {
    tabs: {
      query: vi.fn(async () => tabs.map((tab) => ({ ...tab }))),
      get: vi.fn(async (id: number) => ({ status: 'complete', ...tabs.find((tab) => tab.id === id) })),
      sendMessage: vi.fn(async (id: number) => pages[tabs.find((tab) => tab.id === id)!.url] ?? probe(selectUrl, [])),
      create, remove, reload,
    },
    runtime: { getManifest: () => ({ content_scripts: [] }) },
    scripting: { executeScript: vi.fn(async () => []) },
  });
  return { create, remove, reload };
}

afterEach(() => vi.unstubAllGlobals());

describe('confirmation page', () => {
  it('matches Sber saved categories exactly, not its selection page', () => {
    const page = findBank('sber').confirmationPage!;
    expect(pageMatches(page, savedUrl)).toBe(true);
    expect(pageMatches(page, `${savedUrl}/`)).toBe(true);
    expect(pageMatches(page, selectUrl)).toBe(false);
  });

  it('after a save on the selection page a click reads the saved list in a background tab', async () => {
    // The owner's tab still shows the selection page they saved on.
    const tabs: StubTab[] = [{ id: 1, url: selectUrl }];
    const { create, remove, reload } = stub(tabs, {
      [selectUrl]: probe(selectUrl, [category('АЗС'), category('Транспорт'), category('Аптеки')]),
      [savedUrl]: probe(savedUrl, [
        category('АЗС', { selected: true, confirmed: true }),
        category('Транспорт', { selected: true, confirmed: true }),
      ]),
    });

    const outcome = await probeBank('sber', 'thorough', fast);

    expect(create).toHaveBeenCalledWith({ url: savedUrl, active: false });
    expect(remove).toHaveBeenCalledWith([100]);
    expect(reload).not.toHaveBeenCalled();
    expect(tabs.map((tab) => tab.url)).toEqual([selectUrl]);
    expect(outcome.status).toBe('ready');
    const byName = Object.fromEntries(outcome.probe!.categories.map((item) => [item.name, item]));
    expect(byName['АЗС']).toMatchObject({ selected: true, confirmed: true });
    expect(byName['Транспорт']).toMatchObject({ selected: true, confirmed: true });
    expect(byName['Аптеки']).toMatchObject({ selected: false });
  });

  it('reloads an open saved-categories tab instead of opening another one', async () => {
    const tabs: StubTab[] = [{ id: 1, url: selectUrl }, { id: 2, url: savedUrl }];
    const { create, reload } = stub(tabs, {
      [savedUrl]: probe(savedUrl, [category('АЗС', { selected: true, confirmed: true })]),
    });

    const outcome = await probeBank('sber', 'thorough', fast);

    expect(reload).toHaveBeenCalledWith(2);
    expect(create).not.toHaveBeenCalled();
    expect(outcome.probe?.categories[0]).toMatchObject({ name: 'АЗС', confirmed: true });
  });

  it('an automatic probe neither opens nor reloads anything', async () => {
    const tabs: StubTab[] = [{ id: 1, url: selectUrl }, { id: 2, url: savedUrl }];
    const { create, reload } = stub(tabs, {});
    await probeBank('sber', 'passive', fast);
    expect(create).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
  });
});
