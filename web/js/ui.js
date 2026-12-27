/**
 * Состояние интерфейса: виды/режимы/инструменты, доступность кнопок,
 * оверлей занятости с прогрессом, подсказки об ошибках геометрии и
 * информация об активном угле щита.
 * @module ui
 */
import { S, els, VIEW_LABEL, PARAM_SPECS, CAPS } from './state.js';
import {
  fitView, drawBase, refreshPaintVis, requestUi, updateCursor, canPaint,
} from './canvas.js';

/**
 * Обновляет CSS-градиент дорожки range-слайдера по его значению.
 * @param {HTMLInputElement} input слайдер
 */
export function paintTrack(input) {
  const p = (input.value - input.min) / (input.max - input.min) * 100;
  input.style.setProperty('--p', p + '%');
}

/**
 * Выбирает случайный seed для генерации в ComfyUI.
 * @returns {number} seed
 */
export function rollSeed() {
  return els.seedInput.value = Math.floor(Math.random() * 4294967295);
}

/* ═══ busy ═══ */
let busyTimer = null, busyT0 = 0;

/**
 * Обновляет полосу прогресса в оверлее занятости.
 * @param {number|null} percent процент 0…100 (null — неопределённый прогресс)
 * @param {string|null} [label] подпись стадии
 * @param {boolean} [indeterminate] принудительно неопределённый режим
 */
export function setBusyProgress(percent, label, indeterminate = false) {
  const ind = indeterminate || !Number.isFinite(percent);
  const p = ind ? 0 : Math.max(0, Math.min(100, percent));
  els.busyBar.classList.toggle('indeterminate', ind);
  els.busyBarFill.style.width = (ind ? 35 : p) + '%';
  els.busyBar.setAttribute('aria-valuenow', String(Math.round(p)));
  if (label != null) els.busyLabel.textContent = label;
}

/**
 * Включает/выключает оверлей занятости и таймер длительности.
 * @param {boolean} on занятость
 * @param {string} [label] начальная подпись стадии
 */
export function setBusy(on, label) {
  S.busy = on;
  els.busy.hidden = !on;
  els.topProgress.classList.toggle('run', on);
  if (on) {
    busyT0 = performance.now();
    els.busyTime.textContent = '0.0 с';
    setBusyProgress(8, label || 'Обработка…');
    busyTimer = setInterval(() => {
      els.busyTime.textContent = ((performance.now() - busyT0) / 1000).toFixed(1) + ' с';
    }, 100);
  } else {
    clearInterval(busyTimer); busyTimer = null;
    setBusyProgress(0, '');
  }
  updateGates(); updateCursor(); renderCornerInfo(); requestUi();
}

/* ═══ предупреждения о геометрии и активный угол ═══ */
/**
 * Показывает предупреждение о некорректной геометрии щита.
 * @param {string} msg текст предупреждения
 * @param {number|null} [corner] индекс проблемного угла 0…3
 */
export function showQuadAlert(msg, corner = null) {
  S.quadError = { msg: String(msg || 'Некорректная геометрия щита'), corner };
  els.quadAlert.textContent = S.quadError.msg;
  els.quadAlert.hidden = false;
  requestUi();
}

/** Скрывает предупреждение о геометрии, если оно показано. */
export function clearQuadAlert() {
  if (!S.quadError) return;
  S.quadError = null;
  els.quadAlert.hidden = true;
}

/** Обновляет текстовую подсказку с координатами активного угла. */
export function renderCornerInfo() {
  const i = S.activeCorner;
  const show = S.mode === 'shield' && !!S.quad && S.view !== 'replacement' && S.view !== null &&
    Number.isInteger(i) && i >= 0 && i < 4 && !S.busy;
  els.cornerInfo.hidden = !show;
  if (!show) return;
  const q = S.quad[i];
  const names = ['TL', 'TR', 'BR', 'BL'];
  const name = names[i] || `P${i + 1}`;
  const n = S.quad.length;
  els.cornerInfo.textContent =
    `Точка ${i + 1}/${n} · ${name} · x ${(q[0] * 100).toFixed(1)}% · y ${(q[1] * 100).toFixed(1)}% · Tab — следующая · двойной клик — добавить/удалить`;
}

/* ═══ виды, режимы, инструменты ═══ */
/** Переключает отображаемый слой (source/cleaned/replacement/result). */
export function setView(v) {
  S.view = v;
  if (v !== 'result') { S.compare = false; }
  fitView(); drawBase(); refreshPaintVis();
  els.btnCompare.classList.toggle('active', S.compare);
  els.viewBadge.hidden = !v;
  if (v) {
    els.viewBadge.textContent = VIEW_LABEL[v];
    els.viewBadge.className = 'viewbadge mono v-' + v;
  }
  document.querySelectorAll('.slot').forEach(s => s.classList.toggle('active', s.dataset.view === v));
  els.btnCompare.disabled = !(v === 'result' && S.hasResult);
  updateGates(); requestUi();
}

/** Переключает режим редактора: mask / prompt / shield. */
export function setMode(m) {
  S.mode = m;
  document.querySelectorAll('.tab').forEach(t => {
    const on = t.dataset.mode === m;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', String(on));
  });
  els.maskControls.hidden = m !== 'mask';
  els.promptControls.hidden = m !== 'prompt';
  els.shieldHint.hidden = m !== 'shield';
  refreshPaintVis(); updateCursor(); updateGates(); renderCornerInfo(); requestUi();
}

/** Выбирает инструмент кисти: brush / eraser / protect / occluder. */
export function setTool(t) {
  S.tool = t;
  els.toolBrush.classList.toggle('active', t === 'brush');
  els.toolEraser.classList.toggle('active', t === 'eraser');
  els.toolProtect.classList.toggle('active', t === 'protect');
  els.toolOccluder.classList.toggle('active', t === 'occluder');
  if (t === 'occluder') {
    if (S.mode !== 'shield') setMode('shield');
    if (S.hasResult) setView('result');
  }
  refreshPaintVis(); updateCursor(); updateGates(); requestUi();
}

/**
 * Заполняет или очищает миниатюру слота в киноплёнке.
 * @param {'source'|'cleaned'|'replacement'|'result'} view слот
 * @param {string|null} url адрес изображения или null для очистки
 */
export function setSlot(view, url) {
  const slot = document.querySelector(`.slot[data-view="${view}"]`);
  const img = slot.querySelector('img');
  if (url) { img.src = url; slot.classList.add('has'); slot.disabled = false; }
  else { img.removeAttribute('src'); slot.classList.remove('has', 'active'); slot.disabled = true; }
}

function syncCompareControls(idle) {
  const before = S.compareBase;
  const cleanedOpt = els.compareBaseSel.querySelector('option[value="cleaned"]');
  if (cleanedOpt) cleanedOpt.disabled = !S.cleaned;
  if (S.compareBase === 'cleaned' && !S.cleaned) S.compareBase = 'source';
  els.compareBaseSel.value = S.compareBase;
  els.compareBaseSel.disabled = !(idle && S.hasResult);
  els.compareCtl.hidden = !S.hasResult;
  if (before !== S.compareBase && S.compare && S.view === 'result') drawBase();
}

/** Пересчитывает disabled-состояния всех контролов по текущему состоянию. */
export function updateGates() {
  const idle = !S.busy;
  const paint = canPaint() && idle;
  const hasStrokes = S.strokes.length || S.protectStrokes.length || S.occluderStrokes.length;
  els.btnRunMask.disabled = !(S.sid && S.strokes.length && idle);
  els.btnRunPrompt.disabled = !(S.sid && CAPS.comfyui && els.promptText.value.trim() && idle);
  els.btnUndo.disabled = !(hasStrokes && paint);
  els.btnRedo.disabled = !(S.redoStrokes.length && paint);
  els.btnClearMask.disabled = !(hasStrokes && paint);
  els.toolBrush.disabled = els.toolEraser.disabled = els.toolProtect.disabled = !paint;
  els.toolOccluder.disabled = !(S.hasRepl && idle);
  els.btnExport.disabled = els.btnExport2.disabled = !(S.hasResult && S.quad && S.hasRepl && idle && !S.exportBusy);
  els.btnCleanDl.disabled = !S.cleaned || !idle;
  els.cleanHistory.hidden = !(S.hist.total > 0);
  els.timeline.hidden = !(S.hist.total > 0);
  els.timelineTrack.querySelectorAll('.tl-step').forEach(b => { b.disabled = !idle; });
  els.btnCleanUndo.disabled = !(S.hist.canUndo && idle);
  els.btnCleanRedo.disabled = !(S.hist.canRedo && idle);
  els.btnQuadReset.disabled = !S.hasRepl || !idle || S.detectBusy;
  els.btnQuadOrder.disabled = !(S.hasRepl && S.quad && idle) || S.detectBusy;
  els.btnQuadAuto.disabled = !S.sid || !idle || S.detectBusy;
  els.btnQuadAuto.textContent = S.detectBusy ? 'Ищу…' : 'Найти щит';
  if (els.btnFrameAuto) {
    els.btnFrameAuto.disabled = !S.sid || !idle || S.detectBusy;
    els.btnFrameAuto.textContent = S.detectBusy ? 'Ищу…' : 'Найти рамку';
  }
  els.btnNew.disabled = !idle;
  els.btnSourcePick.disabled = !idle;
  els.btnReplPick.disabled = !idle;
  els.replDrop.classList.toggle('disabled', !idle);
  els.replDrop.setAttribute('aria-disabled', String(!idle));
  els.replGate.classList.toggle('off', !S.hasRepl);
  els.gateHint.hidden = S.hasRepl;
  els.btnCompare.disabled = !(S.view === 'result' && S.hasResult && idle);
  els.btnCompare.classList.toggle('active', S.compare);
  els.btnCompare.title = S.compare ? 'Выключить сравнение до/после' : 'До / После';
  const paramOff = !idle || !S.hasRepl;
  els.statsSel.disabled = paramOff;
  PARAM_SPECS.forEach(([rid]) => { els[rid].disabled = paramOff; });
  els.btnParamsReset.disabled = paramOff;
  els.btnParamUndo.disabled = !(S.paramUndo.length && idle);
  els.btnParamRedo.disabled = !(S.paramRedo.length && idle);
  const presetOff = paramOff || !S.sid;
  els.presetSel.disabled = presetOff;
  els.btnPresetApply.disabled = presetOff || !els.presetSel.value;
  els.presetName.disabled = presetOff;
  els.btnPresetSave.disabled = presetOff;
  els.btnPresetDel.disabled = presetOff || !els.presetSel.value;
  els.fmtSel.disabled = !idle;
  syncCompareControls(idle);
  renderCornerInfo();
  els.btnExportLabel.textContent = S.exportBusy
    ? 'Готовлю файл…'
    : 'Скачать ' + (els.fmtSel.value === 'jpeg' ? 'JPEG' : 'PNG');
  requestUi();
}
