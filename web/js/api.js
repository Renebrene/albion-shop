/**
 * Сетевой слой: JSON API с отменой in-flight запросов, XHR-загрузка с прогрессом,
 * тосты, диалог подтверждения и скачивание blob-файлов.
 * @module api
 */
import { els } from './state.js';

const inflight = new Set();

/**
 * Выполняет JSON-запрос к API и выбрасывает Error с полем status при ошибке.
 * @param {string} path путь запроса
 * @param {unknown} [body] тело запроса (сериализуется в JSON)
 * @param {string} [method] HTTP-метод
 * @param {{signal?: AbortSignal}} [opts] внешний сигнал отмены
 * @returns {Promise<any>} разобранный JSON ответа
 */
export async function api(path, body, method = 'POST', opts = {}) {
  const ctrl = new AbortController();
  if (opts.signal) {
    if (opts.signal.aborted) ctrl.abort();
    else opts.signal.addEventListener('abort', () => ctrl.abort(), { once: true });
  }
  inflight.add(ctrl);
  try {
    const r = await fetch(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      signal: ctrl.signal,
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = new Error(j.detail || ('HTTP ' + r.status));
      err.status = r.status;
      throw err;
    }
    return j;
  } finally {
    inflight.delete(ctrl);
  }
}

/** Отменяет все текущие запросы api() (например, при смене сессии). */
export function abortInflight() {
  for (const c of inflight) c.abort();
  inflight.clear();
}

/**
 * POST-загрузка файла через XMLHttpRequest с прогрессом.
 * @param {string} url адрес загрузки
 * @param {File|Blob} file файл
 * @param {(fraction: number) => void} onProg прогресс 0…1
 * @returns {Promise<any>} JSON ответа сервера
 */
export function xhrUpload(url, file, onProg) {
  return new Promise((res, rej) => {
    const fd = new FormData(); fd.append('file', file);
    const x = new XMLHttpRequest();
    x.open('POST', url);
    x.upload.onprogress = e => { if (e.lengthComputable) onProg(e.loaded / e.total); };
    x.onload = () => {
      try {
        const j = JSON.parse(x.responseText);
        x.status >= 400 ? rej(new Error(j.detail || 'HTTP ' + x.status)) : res(j);
      } catch { rej(new Error('Некорректный ответ сервера')); }
    };
    x.onerror = () => rej(new Error('Сервер недоступен'));
    x.send(fd);
  });
}

/**
 * Показывает тост с необязательной кнопкой-действием.
 * @param {'success'|'error'|'warn'|'info'} type тип тоста
 * @param {string} msg текст
 * @param {{label: string, fn: () => void}} [action] кнопка действия
 */
export function toast(type, msg, action) {
  const t = document.createElement('div');
  t.className = 'toast ' + type;
  const m = document.createElement('div'); m.className = 'tmsg'; m.textContent = msg; t.appendChild(m);
  if (action) {
    const b = document.createElement('button'); b.className = 'tact'; b.textContent = action.label;
    b.onclick = () => { kill(); action.fn(); }; t.appendChild(b);
  }
  const x = document.createElement('button'); x.className = 'tx'; x.textContent = '✕'; x.setAttribute('aria-label', 'Закрыть');
  x.onclick = kill; t.appendChild(x);
  els.toasts.appendChild(t);
  const timer = setTimeout(kill, type === 'error' ? 8000 : 4500);
  function kill() { clearTimeout(timer); t.classList.add('out'); setTimeout(() => t.remove(), 260); }
}

let lastErrToast = 0;

/**
 * Показывает ошибку не чаще раза в 1.5 с, чтобы не засыпать экран тостами.
 * @param {string} m сообщение об ошибке
 */
export const toastErr = m => {
  const n = Date.now();
  if (n - lastErrToast > 1500) { lastErrToast = n; toast('error', m); }
};

/**
 * Оборачивает асинхронный обработчик перехватом ошибок в тост.
 * @template {(...args: any[]) => Promise<any>} F
 * @param {F} fn обработчик
 * @returns {(...args: Parameters<F>) => Promise<void>} безопасный обработчик
 */
export const wrap = fn => async (...a) => {
  try { await fn(...a); }
  catch (e) { if (e.name !== 'AbortError') toast('error', e.message || String(e)); }
};

let confirmCb = null, confirmFocus = null;

/**
 * Открывает модальный диалог подтверждения с фокус-ловушкой.
 * @param {string} title заголовок
 * @param {string} text пояснение
 * @param {string} okLabel подпись кнопки подтверждения
 * @param {() => void} cb действие после подтверждения
 */
export function showConfirm(title, text, okLabel, cb) {
  els.confirmTitle.textContent = title; els.confirmText.textContent = text;
  els.confirmOk.textContent = okLabel; confirmCb = cb;
  confirmFocus = document.activeElement;
  els.confirmBox.hidden = false; els.confirmOk.focus();
}

/** Закрывает диалог подтверждения без вызова callback и возвращает фокус. */
export function hideConfirm() {
  els.confirmBox.hidden = true; confirmCb = null;
  if (confirmFocus && confirmFocus.focus) confirmFocus.focus();
  confirmFocus = null;
}

/**
 * Подтверждает открытый диалог (Enter): закрывает его и вызывает callback.
 * @returns {boolean} true, если подтверждение было выполнено
 */
export function confirmAccept() {
  if (!confirmCb) return false;
  const cb = confirmCb; hideConfirm(); cb();
  return true;
}

/** Подключает обработчики кнопок и подложки диалога подтверждения. */
export function initConfirm() {
  els.confirmOk.addEventListener('click', () => confirmAccept());
  els.confirmCancel.addEventListener('click', hideConfirm);
  els.confirmBox.addEventListener('click', e => { if (e.target === els.confirmBox) hideConfirm(); });
}

/**
 * Скачивает Blob как файл через временную ссылку.
 * @param {Blob} blob содержимое
 * @param {string} [name] имя файла
 */
export function downloadBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name || 'shield.png';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

/**
 * Достаёт имя файла из Content-Disposition ответа или возвращает fallback.
 * @param {Response} r ответ fetch
 * @param {string} fallback запасное имя
 * @returns {string} имя файла
 */
export function filenameFrom(r, fallback) {
  const cd = r.headers.get('content-disposition') || '';
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  return m ? decodeURIComponent(m[1]) : fallback;
}
