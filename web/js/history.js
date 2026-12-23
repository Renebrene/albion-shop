/**
 * Очистка кадров и история очистки: запуск инпейнтинга/промта, применение
 * результата, undo/redo/goto по таймлайну и его отрисовка.
 * @module history
 */
import { S, IMG, els, clamp, loadImg } from './state.js';
import { api, wrap, toast, toastErr } from './api.js';
import { setBusy, setView, setSlot, updateGates, rollSeed } from './ui.js';
import { replayStrokes, maskDataURL, protectDataURL } from './canvas.js';
import { runJob } from './jobs.js';
import { cancelCompose, scheduleCompose } from './compose.js';

const engineName = e => e === 'lama' ? 'LaMa' : e === 'comfyui' ? 'ComfyUI' : 'OpenCV';

/**
 * Применяет снимок истории очистки с сервера к состоянию и таймлайну.
 * @param {{index?: number, total?: number, can_undo?: boolean, can_redo?: boolean, entries?: object[]}} j ответ API
 */
export function applyHistory(j) {
  if (!j) return;
  S.hist = {
    index: Number.isFinite(j.index) ? j.index : S.hist.index,
    total: Number.isFinite(j.total) ? j.total : S.hist.total,
    canUndo: !!j.can_undo, canRedo: !!j.can_redo,
    entries: Array.isArray(j.entries) ? j.entries : S.hist.entries,
  };
  renderTimeline();
  updateGates();
}

/** Перестраивает кнопки таймлайна: шаг 0 «Исходник» и шаги 1…N по entries. */
export function renderTimeline() {
  const total = S.hist.total || 0;
  els.timeline.hidden = !(total > 0);
  els.timelineTrack.replaceChildren();
  if (!total) return;
  const entries = S.hist.entries || [];
  const addStep = (index, num, label, sub, title) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'tl-step';
    const active = index === S.hist.index;
    b.classList.add(active ? 'active' : index < S.hist.index ? 'done' : 'future');
    b.dataset.index = String(index);
    if (active) b.setAttribute('aria-current', 'step');
    b.title = title;
    b.setAttribute('aria-label', index === 0
      ? 'Показать исходник (шаг 0)'
      : `Перейти к шагу ${index} из ${total}: ${label}`);
    const n = document.createElement('span'); n.className = 'tl-num mono'; n.textContent = num;
    const t = document.createElement('span'); t.className = 'tl-lbl'; t.textContent = label;
    b.append(n, t);
    if (sub) {
      const s = document.createElement('span'); s.className = 'tl-sub mono'; s.textContent = sub;
      b.appendChild(s);
    }
    b.disabled = S.busy;
    b.addEventListener('click', () => goToHistory(index));
    els.timelineTrack.appendChild(b);
  };
  addStep(0, '0', 'Исходник', '', 'Показать исходное фото без очистки');
  for (let i = 0; i < total; i++) {
    const e = entries[i];
    if (!e) { addStep(i + 1, String(i + 1), 'Шаг ' + (i + 1), '', 'Шаг истории'); continue; }
    const ms = Number(e.ms);
    const sub = Number.isFinite(ms) && ms > 0
      ? (ms < 10000 ? (ms / 1000).toFixed(1) : String(Math.round(ms / 1000))) + ' с'
      : '';
    const title = `Шаг ${i + 1}: ${engineName(e.engine)}` + (e.note ? ` · ${e.note}` : '') +
      (Number.isFinite(ms) ? ` · ${ms} мс` : '');
    addStep(i + 1, String(i + 1), engineName(e.engine), sub, title);
  }
}

/**
 * Применяет результат очистки: грузит cleaned.png, сбрасывает маску,
 * обновляет историю и переключает вид.
 * @param {object} j результат задачи
 * @param {number} epoch эпоха клиента
 * @param {string} sid идентификатор сессии
 * @returns {Promise<boolean>} true, если результат применён
 */
export async function applyCleanResult(j, epoch, sid) {
  if (!j || epoch !== S.epoch || sid !== S.sid) return false;
  let img;
  try { img = await loadImg(j.url); }
  catch (e) { if (epoch === S.epoch) toastErr(e.message); return false; }
  if (epoch !== S.epoch || sid !== S.sid) return false;
  IMG.cleaned = img;
  S.cleaned = true;
  S.strokes = []; S.protectStrokes = []; S.occluderStrokes = []; S.redoStrokes = [];
  replayStrokes();
  applyHistory(j);
  setSlot('cleaned', j.url);
  setView('cleaned');
  if (j.note) toast('warn', j.note);
  return true;
}

const runMask = wrap(async () => {
  if (!S.strokes.length || S.busy) return;
  const engine = els.engineSel.value;
  const epoch = S.epoch, sid = S.sid;
  const j = await runJob(
    `/api/v1/s/${sid}/jobs/inpaint`,
    { mask: maskDataURL(), protect: S.protectStrokes.length ? protectDataURL() : null, engine, dilate: S.dilate },
    engine === 'lama' ? 'Удаляю объекты · LaMa…' : 'Удаляю объекты · OpenCV…',
  );
  if (!j || !(await applyCleanResult(j, epoch, sid))) return;
  toast('success', `Готово за ${(j.ms / 1000).toFixed(1)} с · ${engineName(j.engine)}`);
  if (S.hasRepl) scheduleCompose();
});

const runPrompt = wrap(async () => {
  if (S.busy) return;
  if (!S.strokes.length) toast('warn', 'Маска не задана: кадр будет перерисован целиком');
  const epoch = S.epoch, sid = S.sid;
  const body = {
    prompt: els.promptText.value.trim(), steps: S.steps,
    denoise: +els.rngDenoise.value / 100, seed: +els.seedInput.value || 0,
    dilate: S.dilate, mask: S.strokes.length ? maskDataURL() : null,
    protect: S.protectStrokes.length ? protectDataURL() : null,
  };
  const j = await runJob(
    `/api/v1/s/${sid}/jobs/inpaint-prompt`, body,
    'Генерирую в ComfyUI… это может занять пару минут',
  );
  if (!j || !(await applyCleanResult(j, epoch, sid))) return;
  toast('success', `ComfyUI готово за ${(j.ms / 1000).toFixed(0)} с`);
  if (S.hasRepl) scheduleCompose();
});

const cleanStep = wrap(async kind => {
  if (!S.sid || S.busy) return;
  const epoch = S.epoch, sid = S.sid;
  cancelCompose();
  setBusy(true, kind === 'undo' ? 'Отменяю очистку…' : 'Возвращаю очистку…');
  let applied = false;
  try {
    const j = await api(`/api/v1/s/${sid}/${kind === 'undo' ? 'undo-clean' : 'redo-clean'}`);
    if (epoch !== S.epoch || sid !== S.sid) return;
    if (j.cleaned) {
      IMG.cleaned = await loadImg(j.url);
      if (epoch !== S.epoch || sid !== S.sid) return;
      S.cleaned = true; setSlot('cleaned', j.url);
    } else {
      delete IMG.cleaned; S.cleaned = false; setSlot('cleaned', null);
    }
    applyHistory(j);
    setView(j.cleaned ? 'cleaned' : 'source');
    applied = true;
    toast('info', kind === 'undo' ? 'Очистка отменена' : 'Очистка возвращена');
  } finally {
    if (epoch === S.epoch && sid === S.sid) {
      setBusy(false);
      if (applied && S.hasRepl && S.quad) scheduleCompose();
    }
  }
});

const goToHistory = wrap(async index => {
  const target = Number(index);
  if (!S.sid || S.busy || !Number.isInteger(target) || target < 0 || target === S.hist.index) return;
  const epoch = S.epoch, sid = S.sid;
  cancelCompose();
  setBusy(true, target === 0 ? 'Возвращаю исходник…' : `Переход к шагу ${target}…`);
  let applied = false;
  try {
    const j = await api(`/api/v1/s/${sid}/history/goto`, { index: target });
    if (epoch !== S.epoch || sid !== S.sid) return;
    if (j.cleaned) {
      IMG.cleaned = await loadImg(j.url);
      if (epoch !== S.epoch || sid !== S.sid) return;
      S.cleaned = true; setSlot('cleaned', j.url);
    } else {
      delete IMG.cleaned; S.cleaned = false; setSlot('cleaned', null);
    }
    applyHistory(j);
    setView(j.cleaned ? 'cleaned' : 'source');
    applied = true;
    toast('info', target === 0 ? 'Показан исходник' : `Шаг ${target} из ${j.total}`);
  } finally {
    if (epoch === S.epoch && sid === S.sid) {
      setBusy(false);
      if (applied && S.hasRepl && S.quad) scheduleCompose();
    }
  }
});

/** Подключает кнопки запуска очистки, undo/redo и настройки шагов/seed. */
export function initHistory() {
  els.btnRunMask.addEventListener('click', runMask);
  els.btnRunPrompt.addEventListener('click', runPrompt);
  els.btnCleanUndo.addEventListener('click', () => cleanStep('undo'));
  els.btnCleanRedo.addEventListener('click', () => cleanStep('redo'));
  els.promptText.addEventListener('input', updateGates);
  els.stepMinus.addEventListener('click', () => { S.steps = clamp(S.steps - 2, 4, 60); els.stepsVal.textContent = S.steps; });
  els.stepPlus.addEventListener('click', () => { S.steps = clamp(S.steps + 2, 4, 60); els.stepsVal.textContent = S.steps; });
  els.btnSeed.addEventListener('click', rollSeed);
}
