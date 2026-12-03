// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import { extractYandexCashbackCategories, parseYandexCashbackCardText, parseYandexPercent } from './cashback';

describe('extractYandexCashbackCategories selector list', () => {
  function item(title: string, description: string, secondaryClass = true) {
    return {
      innerText: `${title}\n${description}`,
      querySelector(selector: string) {
        if (selector.includes('ListItem_title__')) return { textContent: title };
        if (selector.includes('ListItem_descriptionSecondary') && secondaryClass) {
          return { textContent: description };
        }
        if (selector.includes('input[')) return { checked: true };
        return null;
      },
      getAttribute() { return null; },
    };
  }

  it.each(['−', '-'])('excludes a %s50%% delivery discount while keeping cashback conditions', (minus) => {
    const items = [
      item(`${minus}50% Еда и Деливери`, 'Скидка на доставку'),
      item('10% Кинопоиск', 'Билеты в приложении или на сайте', false),
    ];
    const root = {
      querySelectorAll(selector: string) {
        return selector.includes('selector-page-list-item') ? items : [];
      },
    } as unknown as ParentNode;
    expect(extractYandexCashbackCategories(root)).toEqual([
      expect.objectContaining({
        name: 'Кинопоиск', percent: 10, percentLabel: '10%', selected: true,
        description: 'Билеты в приложении или на сайте',
      }),
    ]);
  });

  it('does not reintroduce a discount through fallback extraction', () => {
    const root = {
      querySelectorAll(selector: string) {
        return selector.includes('selector-page-list-item')
          ? [item('−50% Еда и Деливери', 'Скидка на доставку')] : [];
      },
    } as unknown as ParentNode;
    expect(extractYandexCashbackCategories(root)).toEqual([]);
  });
});

describe('parseYandexPercent', () => {
  it('does not promise a discount as cashback', () => {
    expect(parseYandexPercent('−50%')).toEqual({ percent: null, percentLabel: null });
    expect(parseYandexPercent('-50%')).toEqual({ percent: null, percentLabel: null });
  });
  it('parses a selected monthly cashback percentage', () => {
    expect(parseYandexPercent(' 3% ')).toEqual({
      percent: 3,
      percentLabel: '3%',
    });
  });

  it('preserves the up-to qualifier', () => {
    expect(parseYandexPercent('до 5%')).toEqual({
      percent: 5,
      percentLabel: 'до 5%',
    });
  });

  it('handles a non-percentage benefit', () => {
    expect(parseYandexPercent('Яндекс Плюс')).toEqual({
      percent: null,
      percentLabel: null,
    });
  });
});

describe('parseYandexCashbackCardText', () => {
  it('keeps the time limit and additional condition', () => {
    expect(
      parseYandexCashbackCardText(
        'Одежда и обувь\nНе суммируется с категориями\n7%\nещё 43 дня',
      ),
    ).toEqual({
      name: 'Одежда и обувь',
      percent: 7,
      percentLabel: '7%',
      subtitle: 'ещё 43 дня',
      description: 'Не суммируется с категориями',
      expiresInLabel: 'ещё 43 дня',
    });
  });
});

describe('extractYandexCashbackCategories hashed class names', () => {
  // December 2026 markup: CSS-module names became hashed prefixes
  // («ZFzzna_title», «PsKHOq_percent»). Names below are synthetic.
  function row(name: string, percent: string, end = '') {
    return `<li class="sLvCja_block sLvCja_cursorPointer ZFzzna_block"><div class="sLvCja_infoWrapper">` +
      `<div class="ZFzzna_infoWrapper"><div class="kYiO3G_listItemIcon"><div><img class="_4i3WCa_image" src="https://cdn.example.test/${percent}.png"></div></div>` +
      `<div class="ZFzzna_textWrapper"><p class="_7RNufq_block _7RNufq_body2 ZFzzna_title">${name}</p></div></div></div>` +
      `<div class="sLvCja_infoWrapper"><div class="ZFzzna_endSlot"><label class="ZFzzna_endLabel"><div class="ZFzzna_endLabelContainer">` +
      `<p class="_7RNufq_block"><span class="PsKHOq_cashbackValue"><span class="PsKHOq_percent">${percent}</span></span></p></div>` +
      (end ? `<span class="_7RNufq_block _7RNufq_caption1 ZFzzna_endSlotLabel">${end}</span>` : '') +
      `</label></div></div></li>`;
  }

  it('reads categories, percentages, expiry and groups', () => {
    document.body.innerHTML =
      `<div><div>Кешбэк по категориям</div><ul class="t9fWXG_block">${row('Тестовые продукты', '3%')}</ul></div>` +
      `<div><div>Кешбэк в такси</div><ul class="t9fWXG_block">${row('Тестовое такси', '10%', 'ещё 1 день')}</ul></div>`;
    expect(extractYandexCashbackCategories(document)).toEqual([
      expect.objectContaining({
        name: 'Тестовые продукты', percent: 3, percentLabel: '3%', expiresInLabel: null,
        group: 'Кешбэк по категориям', iconUrl: 'https://cdn.example.test/3%.png',
      }),
      expect.objectContaining({
        name: 'Тестовое такси', percent: 10, expiresInLabel: 'ещё 1 день', group: 'Кешбэк в такси',
      }),
    ]);
  });
});

describe('Yandex selector titles', () => {
  it('keeps only the title when the description sits inside the title element', () => {
    document.body.innerHTML = `
      <div data-testid="selector-page-list-item">
        <span class="ListItem_title__abc">5% Яндекс Такси<span class="ListItem_descriptionSecondary__x">За поездки в тарифах «Комфорт», «Комфорт+» и Ultima</span></span>
        <input type="checkbox">
      </div>`;
    const names = extractYandexCashbackCategories(document).map((category) => category.name);
    expect(names).toEqual(['Яндекс Такси']);
  });
});

describe('Yandex selector lines in a background tab', () => {
  it('does not glue the title to its description when innerText has no line breaks', () => {
    document.body.innerHTML = `
      <div data-testid="selector-page-list-item"><div><span>5%</span><span>Кинопоиск</span></div><div>Билеты в приложении или на сайте</div><input type="checkbox"></div>`;
    const item = document.querySelector<HTMLElement>('[data-testid="selector-page-list-item"]')!;
    // A page that is not laid out reports textContent as innerText.
    Object.defineProperty(item, 'innerText', { get: () => item.textContent ?? '' });
    const [category] = extractYandexCashbackCategories(document);
    expect(category).toMatchObject({ name: 'Кинопоиск', description: 'Билеты в приложении или на сайте' });
  });
});
