/**
 * Онбординг и подсказки горячих клавиш: первый запуск, кнопка «?»,
 * закрытие с запоминанием в localStorage.
 * @module onboard
 */
import { els, reduced } from './state.js';

const LS_ONBOARD = 'studio.onboard';

/**
 * Показывает панель онбординга.
 * @param {boolean} focusIt true — прокрутить к панели и перевести фокус на закрытие
 */
export function showOnboard(focusIt) {
  if (!els.onboard) return;
  els.onboard.hidden = false;
  if (focusIt) {
    els.onboard.scrollIntoView({ block: 'nearest', behavior: reduced ? 'auto' : 'smooth' });
    els.btnOnboardClose?.focus({ preventScroll: true });
  }
}

/**
 * Скрывает панель онбординга и запоминает факт показа в localStorage.
 * @param {boolean} [persist] true — записать флаг в localStorage
 */
export function hideOnboard(persist = true) {
  if (!els.onboard) return;
  els.onboard.hidden = true;
  if (persist) {
    try { localStorage.setItem(LS_ONBOARD, '1'); } catch { /* нет хранилища */ }
  }
}

function showHints() {
  if (!els.hints) return;
  els.hints.hidden = false;
  els.btnHelp?.setAttribute('aria-expanded', 'true');
  els.btnHelp?.classList.add('active');
}
function hideHints() {
  if (!els.hints) return;
  els.hints.hidden = true;
  els.btnHelp?.setAttribute('aria-expanded', 'false');
  els.btnHelp?.classList.remove('active');
}

/**
 * Подключает кнопки помощи/закрытия и показывает онбординг при первом заходе.
 */
export function initOnboard() {
  els.btnHelp?.setAttribute('aria-expanded', 'false');
  els.btnHelp?.addEventListener('click', () => {
    if (!els.hints || els.hints.hidden) showHints();
    else hideHints();
  });
  els.btnOnboardClose?.addEventListener('click', () => {
    hideOnboard();
    els.btnHelp?.focus();
  });
  let seen = false;
  try { seen = !!localStorage.getItem(LS_ONBOARD); } catch { seen = false; }
  if (!seen) showOnboard(false);
}
