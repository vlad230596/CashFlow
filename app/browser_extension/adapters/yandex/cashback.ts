import type { CashbackCategory } from '../types';

export type YandexCashbackCategory = CashbackCategory;

type ParsedYandexCardText = Pick<
  YandexCashbackCategory,
  'name' | 'percent' | 'percentLabel' | 'subtitle' | 'description' | 'expiresInLabel'
>;

export function parseYandexPercent(rawValue: string): Pick<
  YandexCashbackCategory,
  'percent' | 'percentLabel'
> {
  const value = rawValue.replace(/\s+/g, ' ').trim();
  if (/[−-]\s*\d+(?:[.,]\d+)?\s*%/.test(value)) {
    return { percent: null, percentLabel: null };
  }
  const match = value.match(/(\d+(?:[.,]\d+)?)\s*%/);

  if (!match) return { percent: null, percentLabel: null };

  const number = match[1]!;
  const prefix = /^до\s/i.test(value) ? 'до ' : '';

  return {
    percent: Number(number.replace(',', '.')),
    percentLabel: `${prefix}${number}%`,
  };
}

export function parseYandexCashbackCardText(rawText: string): ParsedYandexCardText | null {
  const lines = rawText
    .split(/\n+/)
    .map((line) => line.replace(/\s+/g, ' ').trim())
    .filter(Boolean);
  const percentIndex = lines.findIndex((line) => /^\d+(?:[.,]\d+)?\s*%$/.test(line));

  if (!lines[0] || percentIndex < 0) return null;

  const parsedPercent = parseYandexPercent(lines[percentIndex]!);
  const expiresInLabel =
    lines.find((line) => /^ещё\s+\d+\s+(?:день|дня|дней)$/i.test(line)) ?? null;
  const details = lines.filter(
    (line, index) => index !== 0 && index !== percentIndex && line !== expiresInLabel,
  );

  return {
    name: lines[0],
    ...parsedPercent,
    subtitle: expiresInLabel,
    description: details.length ? details.join('\n') : null,
    expiresInLabel,
  };
}

/*
 * Yandex builds its CSS-module class names in several shapes over time:
 * «SelectorListItem_title__a1», «SelectorListItem-module__x__title» and, since
 * December 2026, hashed prefixes such as «ZFzzna_title». Match a class by its
 * local part so a renamed module does not silently empty the import.
 */
function hasClassPart(element: Element, part: string): boolean {
  const pattern = new RegExp(`(?:^|_)${part}(?:__[\\w-]+)?$`);
  return [...element.classList].some((token) => pattern.test(token));
}

function findByClassPart<T extends HTMLElement>(root: ParentNode, part: string): T | null {
  for (const element of root.querySelectorAll<T>('[class]')) {
    if (hasClassPart(element, part)) return element;
  }
  return null;
}

function classPartText(root: ParentNode, part: string): string | null {
  return findByClassPart(root, part)?.textContent?.replace(/\s+/g, ' ').trim() || null;
}

function extractFullYandexCashbackCategories(root: ParentNode): YandexCashbackCategory[] {
  const categories = new Map<string, YandexCashbackCategory>();

  for (const item of root.querySelectorAll<HTMLElement>('li[class]')) {
    if (!hasClassPart(item, 'block')) continue;
    const name = classPartText(item, 'title');
    const percentText = classPartText(item, 'percent');
    if (!name || !percentText) continue;

    const parsedPercent = parseYandexPercent(percentText);
    if (parsedPercent.percent == null) continue;

    const expiresInLabel = classPartText(item, 'endSlotLabel');
    const description = classPartText(item, 'subtitle');

    const list = item.closest<HTMLUListElement>('ul');
    const group = list?.previousElementSibling?.textContent?.replace(/\s+/g, ' ').trim() || null;
    const image = item.querySelector<HTMLImageElement>('img');
    let icon: HTMLElement | null = image?.parentElement ?? null;
    while (icon && icon !== item && !hasClassPart(icon, 'listItemIcon')) icon = icon.parentElement;
    if (icon === item) icon = null;
    const category: YandexCashbackCategory = {
      type: 'standard',
      name,
      ...parsedPercent,
      subtitle: expiresInLabel,
      description,
      expiresInLabel,
      iconUrl: image?.currentSrc || image?.src || null,
      iconBackgroundColor: icon ? getComputedStyle(icon).backgroundColor : null,
      selected: true,
      confirmed: typeof location !== 'undefined' && location.pathname === '/cashback/current' &&
        !item.querySelector('input[type="checkbox"], input[type="radio"], [role="checkbox"], [role="radio"]'),
      group,
    };

    categories.set(`${category.name}\u0000${category.percentLabel}`, category);
  }

  return [...categories.values()];
}

/**
 * The title element can hold the description as a child; its textContent then
 * glues them without a space («5% Яндекс ТаксиЗа поездки…»), which made a
 * second, over-long category next to the right one. Only the title's own text
 * is kept.
 */
function ownTitleText(title: HTMLElement | null): string | null {
  if (!title) return null;
  let text = title.textContent ?? '';
  for (const nested of title.querySelectorAll?.('[class*="ListItem_description"], [class*="ListItem_subtitle"]') ?? []) {
    const inner = nested.textContent ?? '';
    if (inner) text = text.replace(inner, ' ');
  }
  return text.replace(/\s+/g, ' ').trim() || null;
}

/**
 * Visible lines of a list item. In a background tab the page is not laid out
 * and innerText degrades to textContent, gluing «5% Яндекс Такси» to «За
 * поездки…» on one line; separate text nodes keep the lines apart.
 */
function itemLines(item: HTMLElement): string[] {
  const normalize = (line: string) => line.replace(/\s+/g, ' ').trim();
  const fromText = (item.innerText ?? '').split(/\n+/).map(normalize).filter(Boolean);
  if (fromText.length > 1 || typeof document === 'undefined' || !document.createTreeWalker) return fromText;
  const nodes: string[] = [];
  const walker = document.createTreeWalker(item, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const line = normalize(walker.currentNode.textContent ?? '');
    if (line) nodes.push(line);
  }
  // «5%» and «Яндекс Такси» may be separate nodes of one title line.
  const merged: string[] = [];
  for (const line of nodes) {
    const previous = merged.at(-1);
    if (previous && /^[−-]?\d+(?:[.,]\d+)?\s*%$/.test(previous)) merged[merged.length - 1] = `${previous} ${line}`;
    else merged.push(line);
  }
  return merged.length > 1 ? merged : fromText;
}

function extractYandexSelectorCategories(root: ParentNode): YandexCashbackCategory[] {
  const categories = new Map<string, YandexCashbackCategory>();

  for (const item of root.querySelectorAll<HTMLElement>(
    '[data-testid="selector-page-list-item"], [data-test-id="selector-page-list-item"]',
  )) {
    const lines = itemLines(item);
    const title = ownTitleText(item.querySelector<HTMLElement>('[class*="ListItem_title__"]'))
      ?? lines.find((line) => /^[−-]?\d+(?:[.,]\d+)?\s*%\s+\S/.test(line));
    const match = title?.match(/^([−-]?\d+(?:[.,]\d+)?)\s*%\s+(.+?)$/);
    if (!match) continue;

    // Delivery discounts are not cashback, even when selected in the same list.
    const parsedPercent = parseYandexPercent(`${match[1]}%`);
    if (parsedPercent.percent == null) continue;

    const image = item.querySelector<HTMLImageElement>('img');
    const input = item.querySelector<HTMLInputElement>('input[type="checkbox"], input[type="radio"]');
    const selected = input?.checked ?? item.getAttribute('aria-checked') === 'true';
    const category: YandexCashbackCategory = {
      type: 'standard',
      name: match[2]!,
      ...parsedPercent,
      subtitle: null,
      description: item
        .querySelector<HTMLElement>('[class*="ListItem_descriptionSecondary"]')
        ?.textContent?.replace(/\s+/g, ' ').trim() ||
        lines.filter((line) => line !== title).join('\n') || null,
      iconUrl: image?.currentSrc || image?.src || null,
      iconBackgroundColor: null,
      selected,
      group: 'Доступные категории',
      expiresInLabel: null,
    };
    categories.set(`${category.name}\u0000${category.percentLabel}`, category);
  }

  return [...categories.values()];
}

export function extractYandexCashbackCategories(
  root: ParentNode = document,
): YandexCashbackCategory[] {
  const selectorCategories = extractYandexSelectorCategories(root);
  if (selectorCategories.length) return selectorCategories;

  const fullCategories = extractFullYandexCashbackCategories(root);
  if (fullCategories.length) return fullCategories;

  const cards = root.querySelectorAll<HTMLElement>(
    '[class*="CashbackStatusWidget-module__cashbackContainer"]',
  );
  const categories = new Map<string, YandexCashbackCategory>();

  for (const card of cards) {
    const image = card.querySelector<HTMLImageElement>('img[alt]');
    const name = image?.alt.replace(/\s+/g, ' ').trim();
    if (!image || !name) continue;

    const parsedPercent = parseYandexPercent(card.innerText);
    if (parsedPercent.percent == null) continue;

    const icon = image.parentElement;
    const category: YandexCashbackCategory = {
      type: 'standard',
      name,
      ...parsedPercent,
      subtitle: null,
      description: null,
      iconUrl: image.currentSrc || image.src || null,
      iconBackgroundColor: icon ? getComputedStyle(icon).backgroundColor : null,
      selected: true,
      group: 'Выгода с Пэй',
      expiresInLabel: null,
    };

    categories.set(`${category.name}\u0000${category.percentLabel}`, category);
  }

  return [...categories.values()];
}

/**
 * The current-month page initially shows a few categories and an
 * "Ещё N категорий" control. Returns true when the control was clicked.
 */
export function expandYandexCategories(root: ParentNode = document): boolean {
  if (typeof location !== 'undefined' && location.pathname !== '/cashback/current') return false;
  const more = [...root.querySelectorAll<HTMLElement>('button, [role="button"]')]
    .find((element) => /Ещ[её]\s+\d+\s+категори/i.test((element.innerText || element.textContent || '').replace(/\s+/g, ' ').trim()));
  more?.click();
  return Boolean(more);
}
