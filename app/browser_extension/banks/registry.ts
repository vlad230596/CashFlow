import type { BankId } from '../adapters/types';

export type CollectPage = {
  url: string;
  /** URL fragment that identifies the page in any tab. */
  match: string;
  /** Russian name shown in the side panel next to the page's problems. */
  label: string;
  /**
   * Match the URL path exactly instead of by fragment, for a page whose path
   * is a prefix of another one (Sber's saved list vs. its selection page).
   */
  exactPath?: boolean;
};

export type BankDefinition = {
  id: BankId;
  name: string;
  startUrl: string;
  tabPatterns: string[];
  preferredUrlParts: string[];
  /**
   * Pages that together hold the bank's categories. A clicked collection
   * opens the missing ones in background tabs, reads them and closes them
   * again, so the user's own tab is never navigated. Results are merged.
   */
  collectPages?: CollectPage[];
  /**
   * Where the bank shows the categories saved for the month. After the owner
   * saves a choice the tab stays on the selection page, which does not show
   * the bank's confirmation, so «Проверить подтверждение в банках» (a clicked
   * collection) reloads this page, or opens it in a background tab and closes
   * it again. Never a selection page.
   */
  confirmationPage?: CollectPage;
};

export const BANKS: BankDefinition[] = [
  {
    id: 'tbank',
    name: 'Т-Банк',
    startUrl: 'https://www.tbank.ru/mybank/bonuses/',
    tabPatterns: ['https://www.tbank.ru/*', 'https://id.tbank.ru/*'],
    preferredUrlParts: ['/mybank/bonuses'],
    confirmationPage: {
      url: 'https://www.tbank.ru/mybank/bonuses/',
      match: '/mybank/bonuses',
      exactPath: true,
      label: 'Бонусы',
    },
  },
  {
    id: 'yandex',
    name: 'Яндекс Пэй',
    startUrl:
      'https://sp.yandex.ru/cashback?utm_source=cashflow&utm_medium=extension&retRoute=internal',
    tabPatterns: ['https://bank.yandex.ru/*', 'https://sp.yandex.ru/*'],
    preferredUrlParts: ['/cashback?', '/cashback/current'],
  },
  {
    id: 'alfa',
    name: 'Альфа-Банк',
    startUrl: 'https://web.alfabank.ru/marketplace/?loyaltyType=104',
    tabPatterns: ['https://web.alfabank.ru/*', 'https://private.auth.alfabank.ru/*'],
    preferredUrlParts: ['/marketplace/?loyaltyType=104', '/marketplace/'],
  },
  {
    id: 'sber',
    name: 'СберБанк',
    startUrl:
      'https://online.sberbank.ru/app/loyalty/main/categories/select',
    tabPatterns: ['https://online.sberbank.ru/*'],
    preferredUrlParts: ['/loyalty/main/categories/select', '/loyalty/main/categories'],
    confirmationPage: {
      url: 'https://online.sberbank.ru/app/loyalty/main/categories',
      match: '/app/loyalty/main/categories',
      exactPath: true,
      label: 'Мои категории',
    },
  },
  {
    id: 'ozon',
    name: 'Ozon Банк',
    startUrl: 'https://finance.ozon.ru/lk/favorite-categories-v3?type=current&fromHome=true',
    tabPatterns: ['https://finance.ozon.ru/*'],
    preferredUrlParts: ['/lk/favorite-categories', '/lk/cashback', '/lk/bonus'],
    // The saved month (with each category's cap in its detail sheet) and the
    // choice for the month are two different routes.
    collectPages: [
      { url: 'https://finance.ozon.ru/lk/cashback', match: '/lk/cashback', label: 'Кешбэк месяца' },
      {
        url: 'https://finance.ozon.ru/lk/favorite-categories-v3?type=current&fromHome=true',
        match: '/lk/favorite-categories',
        label: 'Выбор категорий',
      },
    ],
    confirmationPage: { url: 'https://finance.ozon.ru/lk/cashback', match: '/lk/cashback', label: 'Кешбэк месяца' },
  },
  {
    id: 'vtb',
    name: 'ВТБ',
    startUrl: 'https://online.sbpvtb.ru/home',
    tabPatterns: ['https://online.sbpvtb.ru/*'],
    preferredUrlParts: ['/bonus/categories', '/bonus', '/home'],
    confirmationPage: {
      url: 'https://online.sbpvtb.ru/bonus/categories/months',
      match: '/bonus/categories/months',
      exactPath: true,
      label: 'Категории месяца',
    },
  },
];

export const DEFAULT_BANK_IDS = BANKS.map((bank) => bank.id);

export function findBank(id: BankId): BankDefinition {
  return BANKS.find((bank) => bank.id === id)!;
}
