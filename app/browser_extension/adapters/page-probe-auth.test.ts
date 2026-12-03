// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { detectAuthenticationStatus } from './page-probe';

afterEach(() => {
  document.title = '';
  document.body.innerHTML = '';
});

describe('detectAuthenticationStatus', () => {
  it('does not treat a signed-in Sber page with a «Вход» title as a login', () => {
    document.title = 'Вход - СберБанк Онлайн';
    document.body.innerHTML = '<main>Главный Накопления Платежи Войти другим способом</main>';
    expect(
      detectAuthenticationStatus('sber', [], 'https://online.sberbank.ru/app/main'),
    ).toBe('unknown');
  });

  it('still reports a login form', () => {
    document.title = 'Вход - СберБанк Онлайн';
    document.body.innerHTML = '<form>Вход в СберБанк Онлайн <input type="password"></form>';
    expect(
      detectAuthenticationStatus('sber', [], 'https://online.sberbank.ru/app/login'),
    ).toBe('authentication_required');
  });
});
