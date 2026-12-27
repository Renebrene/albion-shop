/**
 * Композит замены на щите: живой предпросмотр, экспорт, параметры цвета/света
 * с историей и пресетами, геометрия щита (сброс/упорядочивание), сравнение
 * «до/после» и выбор базы сравнения.
 * @module compose
 */
import { S, IMG, els, CAPS, PARAM_DEFAULTS, PARAM_SPECS, cloneParams, loadImg } from './state.js';
import { orderQuad, quadValid } from './geometry.js';
import {
  api, toast, toastErr, wrap, downloadBlob, filenameFrom,
} from './api.js';
import {
  drawBase, updateCursor, requestUi, flash, occluderDataURL,
} from './canvas.js';
import {
  paintTrack, updateGates, setSlot, setView, setMode, clearQuadAlert, showQuadAlert, renderCornerInfo,
} from './ui.js';

/* ═══ параметры композита: история и пресеты ═══ */
let syncingParams = false;
let paramCoalesce = { key: '', t: 0 };

/** Перерисовывает все инпуты параметров из S.params без записи в историю. */
export function paintParamInputs() {
  syncingParams = true;
  try {
    PARAM_SPECS.forEach(([rid, oid, key, fmt]) => {
      const input = els[rid], v = Number(S.params[key]);
      input.value = String(v);
      paintTrack(input);
      els[oid].textContent = fmt(v);
    });
    els.statsSel.value = S.params.stats;
  } finally { syncingParams = false; }
}

function paramsEqual(a, b) {
  for (const k of Object.keys(PARAM_DEFAULTS)) if (a[k] !== b[k]) return false;
  return true;
}

function pushParamUndo(key) {
  const now = performance.now();
  if (key && paramCoalesce.key === key && now - paramCoalesce.t < 600) {
    paramCoalesce.t = now;
    return;
  }
  S.paramUndo.push(cloneParams(S.params));
  if (S.paramUndo.length > 60) S.paramUndo.shift();
  S.paramRedo = [];
  paramCoalesce = { key: key || '', t: now };
}

function applyParams(next, opts = {}) {
  const merged = cloneParams(next);
  if (!['shield', 'surround', 'mix'].includes(merged.stats)) merged.stats = 'shield';
  if (paramsEqual(S.params, merged)) return false;
  if (opts.record !== false) pushParamUndo(opts.key || '');
  S.params = merged;
  paintParamInputs();
  scheduleCompose();
  updateGates();
  return true;
}

/** Отменяет последнее изменение параметров композита. */
export function undoParams() {
  if (S.busy || !S.paramUndo.length) return;
  S.paramRedo.push(cloneParams(S.params));
  if (S.paramRedo.length > 60) S.paramRedo.shift();
  S.params = cloneParams(S.paramUndo.pop());
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs(); scheduleCompose(); updateGates();
  toast('info', 'Параметры отменены');
}

/** Повторяет отменённое изменение параметров композита. */
export function redoParams() {
  if (S.busy || !S.paramRedo.length) return;
  S.paramUndo.push(cloneParams(S.params));
  if (S.paramUndo.length > 60) S.paramUndo.shift();
  S.params = cloneParams(S.paramRedo.pop());
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs(); scheduleCompose(); updateGates();
  toast('info', 'Параметры возвращены');
}

/**
 * Перерисовывает выпадающий список пресетов сессии.
 * @param {string} [selected] имя пресета, который нужно оставить выбранным
 */
export function renderPresets(selected) {
  const prev = selected != null ? selected : els.presetSel.value;
  const names = Object.keys(S.presets || {}).sort((a, b) => a.localeCompare(b, 'ru'));
  const first = document.createElement('option');
  first.value = '';
  first.textContent = names.length ? '— выбрать —' : '— нет пресетов —';
  els.presetSel.replaceChildren(first, ...names.map(name => {
    const o = document.createElement('option'); o.value = name; o.textContent = name; return o;
  }));
  if (prev && names.includes(prev)) els.presetSel.value = prev;
  updateGates();
}

/** Сбрасывает параметры, историю параметров и пресеты при новой/восстановленной сессии. */
export function resetComposeState() {
  S.exportBusy = false;
  S.params = cloneParams();
  S.paramUndo = []; S.paramRedo = [];
  S.presets = {};
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs();
  renderPresets('');
}

/* ═══ геометрия щита по умолчанию ═══ */
/** Ставит quad по центру кадра с учётом пропорций фото замены. */
export function initQuad() {
  const ar = (S.replH / S.replW) * (S.srcW / S.srcH);
  let w = .62, h = w * ar;
  if (h > .7) { h = .7; w = h / ar; }
  S.quad = [[.5 - w / 2, .5 - h / 2], [.5 + w / 2, .5 - h / 2], [.5 + w / 2, .5 + h / 2], [.5 - w / 2, .5 + h / 2]];
  S.quadAuto = false;
  S.activeCorner = 0;
  clearQuadAlert();
  renderCornerInfo();
}

/* ═══ композитинг (живой предпросмотр) ═══ */
let composeTimer = 0, lastCompose = 0, reqSeq = 0, composeBusy = false, composePending = false, composeAbort = null;

/** Отменяет запланированный/идущий запрос предпросмотра и сбрасывает индикатор рендера. */
export function cancelCompose() {
  clearTimeout(composeTimer); composeTimer = 0;
  composePending = false; composeBusy = false;
  reqSeq++;
  if (composeAbort) { composeAbort.abort(); composeAbort = null; }
  els.renderDot.hidden = true;
}

/** Планирует обновление живого предпросмотра с коалесцированием запросов. */
export function scheduleCompose() {
  if (!S.sid || !S.hasRepl || !S.quad || S.busy) return;
  els.renderDot.hidden = false;
  composePending = true;
  if (composeBusy || composeTimer) return;
  const wait = Math.max(0, 160 - (performance.now() - lastCompose));
  composeTimer = setTimeout(() => { composeTimer = 0; doCompose(); }, wait);
}

async function doCompose() {
  if (composeBusy || !composePending) return;
  if (!S.sid || !S.hasRepl || !S.quad) { composePending = false; els.renderDot.hidden = true; return; }
  composePending = false; composeBusy = true;
  lastCompose = performance.now();
  const seq = ++reqSeq, epoch = S.epoch, sid = S.sid;
  const ctrl = new AbortController(); composeAbort = ctrl;
  try {
    const j = await api(`/api/v1/s/${sid}/compose`, {
      quad: S.quad,
      params: S.params,
      occluder: S.occluderStrokes.length ? occluderDataURL() : null,
    }, 'POST', { signal: ctrl.signal });
    if (seq !== reqSeq || epoch !== S.epoch || sid !== S.sid) return;
    const img = await loadImg(j.url);
    if (seq !== reqSeq || epoch !== S.epoch || sid !== S.sid) return;
    IMG.result = img; S.hasResult = true;
    // Не сбрасываем ошибку конкретного угла от устаревшего запроса: её снимает
    // только корректное действие пользователя (валидный сдвиг/сброс/порядок).
    if (!S.quadError || S.quadError.corner == null) clearQuadAlert();
    setSlot('result', j.url);
    setView('result'); flash(); updateGates();
  } catch (e) {
    if (e.name !== 'AbortError' && seq === reqSeq && epoch === S.epoch) {
      if (e.status === 422) showQuadAlert(e.message);
      else toastErr(e.message);
    }
  } finally {
    if (epoch === S.epoch) {
      if (seq === reqSeq) { composeBusy = false; composeAbort = null; }
      if (composePending) doCompose();
      else if (!composeBusy) els.renderDot.hidden = true;
    }
  }
}

/* ═══ экспорт ═══ */
/* Экспорт — stateless POST: сервер рендерит именно текущие quad/params,
   а не «последнее сохранённое» состояние сессии. */
const doExport = wrap(async () => {
  if (!S.hasResult || !S.quad || !S.hasRepl || S.exportBusy || S.busy) return;
  const epoch = S.epoch, sid = S.sid, fmt = els.fmtSel.value;
  S.exportBusy = true; updateGates();
  try {
    const r = await fetch(`/api/v1/s/${sid}/export`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        quad: S.quad, params: S.params, fmt, base: 'current',
        occluder: S.occluderStrokes.length ? occluderDataURL() : null,
      }),
    });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.detail || ('HTTP ' + r.status));
    }
    if (epoch !== S.epoch || sid !== S.sid) return;
    const blob = await r.blob();
    if (epoch !== S.epoch || sid !== S.sid) return;
    const fallback = `shield_${sid}.${fmt === 'jpeg' ? 'jpg' : 'png'}`;
    downloadBlob(blob, filenameFrom(r, fallback));
    const ms = r.headers.get('x-render-ms');
    toast('success', 'Экспорт готов' + (ms ? ` · рендер ${(ms / 1000).toFixed(1)} с` : ''));
  } finally {
    S.exportBusy = false; updateGates();
  }
});

/** Подключает обработчики параметров, пресетов, геометрии, сравнения и экспорта. */
export function initCompose() {
  PARAM_SPECS.forEach(([rid, oid, key, fmt]) => {
    const input = els[rid], out = els[oid];
    const h = () => {
      paintTrack(input);
      out.textContent = fmt(+input.value);
      if (syncingParams) return;
      applyParams({ ...S.params, [key]: +input.value }, { key });
    };
    input.addEventListener('input', h);
    paintTrack(input); out.textContent = fmt(+input.value);
  });
  els.statsSel.addEventListener('change', () => {
    if (syncingParams) return;
    applyParams({ ...S.params, stats: els.statsSel.value });
  });
  els.btnParamUndo.addEventListener('click', undoParams);
  els.btnParamRedo.addEventListener('click', redoParams);
  els.btnParamsReset.addEventListener('click', () => {
    const changed = applyParams(PARAM_DEFAULTS);
    toast('info', changed ? 'Параметры замены сброшены к значениям по умолчанию' : 'Параметры уже по умолчанию');
  });

  els.presetSel.addEventListener('change', updateGates);
  els.btnPresetApply.addEventListener('click', () => {
    const name = els.presetSel.value;
    const p = S.presets[name];
    if (!p) { toast('warn', 'Выберите сохранённый пресет'); return; }
    updateGates();
    if (applyParams(p, { record: true })) toast('success', `Пресет «${name}» применён`);
    else toast('info', `Параметры уже совпадают с «${name}»`);
  });
  els.presetName.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); els.btnPresetSave.click(); }
  });
  els.btnPresetSave.addEventListener('click', wrap(async () => {
    if (!S.sid) { toast('warn', 'Сначала загрузите фото щита'); return; }
    if (S.busy) return;
    const name = els.presetName.value.trim();
    if (!name) { els.presetName.focus(); toast('warn', 'Введите имя пресета'); return; }
    const epoch = S.epoch, sid = S.sid;
    const j = await api(`/api/v1/s/${sid}/presets`, { name, params: cloneParams(S.params) });
    if (epoch !== S.epoch || sid !== S.sid) return;
    S.presets = j.presets || {};
    els.presetName.value = '';
    renderPresets(name);
    toast('success', `Пресет «${name}» сохранён в сессии`);
  }));
  els.btnPresetDel.addEventListener('click', wrap(async () => {
    const name = els.presetSel.value;
    if (!name || !S.sid || S.busy) return;
    const epoch = S.epoch, sid = S.sid;
    const j = await api(`/api/v1/s/${sid}/presets/${encodeURIComponent(name)}`, null, 'DELETE');
    if (epoch !== S.epoch || sid !== S.sid) return;
    S.presets = j.presets || {};
    renderPresets('');
    toast('info', `Пресет «${name}» удалён`);
  }));

  els.btnQuadReset.addEventListener('click', () => {
    if (!S.hasRepl || S.busy) return;
    initQuad();
    scheduleCompose();
    toast('info', 'Углы сброшены по центру');
  });

  /* ═══ автопоиск щита (4.3): предварительный quad с ручной доводкой ═══ */
  const sameQuadPts = (a, b) => !!a && !!b && a.length === 4 && b.length === 4 &&
    a.every((p, i) => Math.abs(p[0] - b[i][0]) < 1e-6 && Math.abs(p[1] - b[i][1]) < 1e-6);

  function applyAutoCandidate(cands, idx) {
    const c = cands[idx];
    if (!c || !quadValid(c.quad)) return false;
    S.quad = c.quad.map(p => [+p[0], +p[1]]);
    S.quadAuto = true;
    S.activeCorner = 0;
    S.quadCands = cands;
    S.quadCandIdx = idx;
    clearQuadAlert();
    if (S.mode !== 'shield') setMode('shield');
    renderCornerInfo();
    if (S.hasRepl) scheduleCompose();
    else { updateGates(); requestUi(); }
    return true;
  }

  els.btnQuadAuto.addEventListener('click', wrap(async () => {
    if (!S.sid || S.busy || S.detectBusy) return;
    // Повторное нажатие перебирает уже найденных кандидатов, пока пользователь
    // не сдвинул углы вручную; после ручной правки — новый запрос к серверу.
    const canCycle = S.quadCands.length > 1 && S.quadAuto &&
      S.quadCandIdx >= 0 && S.quadCandIdx < S.quadCands.length - 1 &&
      sameQuadPts(S.quad, S.quadCands[S.quadCandIdx].quad);
    if (canCycle) {
      const next = S.quadCandIdx + 1;
      if (applyAutoCandidate(S.quadCands, next)) {
        const c = S.quadCands[next];
        toast('success', `Вариант ${next + 1} из ${S.quadCands.length} · ${(c.score * 100).toFixed(0)}%`);
      }
      return;
    }
    const epoch = S.epoch, sid = S.sid;
    S.detectBusy = true; updateGates();
    try {
      const j = await api(`/api/v1/s/${sid}/detect-shield`, {}, 'POST');
      if (epoch !== S.epoch || sid !== S.sid) return;
      S.quadCands = Array.isArray(j.candidates) ? j.candidates : [];
      S.quadCandIdx = -1;
      if (!j.found || !j.quad || !quadValid(j.quad)) {
        toast('warn', j.note || 'Щит не найден — поставьте углы вручную');
        return;
      }
      if (!applyAutoCandidate(S.quadCands.length ? S.quadCands : [{ quad: j.quad, score: j.score }], 0)) {
        toast('warn', 'Детектор вернул некорректные углы');
        return;
      }
      const src = j.engine === 'ml-onnx' ? 'YOLO-World ONNX' : 'контурный детектор';
      const more = S.quadCands.length > 1 ? ` · вариант 1 из ${S.quadCands.length} (нажмите ещё раз)` : '';
      toast('success', `Щит найден: ${src} · ${j.ms} мс · ${(j.score * 100).toFixed(0)}%${more}`);
    } finally {
      if (epoch === S.epoch && sid === S.sid) { S.detectBusy = false; updateGates(); }
    }
  }));

  els.btnFrameAuto?.addEventListener('click', wrap(async () => {
    if (!S.sid || S.busy || S.detectBusy) return;
    const epoch = S.epoch, sid = S.sid;
    S.detectBusy = true; updateGates();
    try {
      const j = await api(`/api/v1/s/${sid}/detect-frame`, {}, 'POST');
      if (epoch !== S.epoch || sid !== S.sid) return;
      S.quadCands = Array.isArray(j.candidates) ? j.candidates : [];
      S.quadCandIdx = -1;
      if (!j.found || !j.quad || !quadValid(j.quad)) {
        toast('warn', j.note || 'Рамка не найдена — поставьте углы вручную');
        return;
      }
      if (!applyAutoCandidate(S.quadCands.length ? S.quadCands : [{ quad: j.quad, score: j.score }], 0)) {
        toast('warn', 'Детектор рамки вернул некорректные углы');
        return;
      }
      toast('success', `Рамка найдена · ${j.ms} мс`);
    } finally {
      if (epoch === S.epoch && sid === S.sid) { S.detectBusy = false; updateGates(); }
    }
  }));
  els.btnQuadOrder.addEventListener('click', () => {
    if (!S.quad || !S.hasRepl || S.busy) return;
    const ordered = orderQuad(S.quad);
    if (!ordered || !quadValid(ordered)) {
      showQuadAlert('Углы вырождены или самопересекаются — сдвиньте их и упорядочите снова');
      return;
    }
    const changed = ordered.some((p, i) =>
      Math.abs(p[0] - S.quad[i][0]) > 1e-9 || Math.abs(p[1] - S.quad[i][1]) > 1e-9);
    S.quad = ordered;
    S.activeCorner = 0;
    clearQuadAlert();
    renderCornerInfo();
    scheduleCompose();
    requestUi();
    toast('info', changed ? 'Углы упорядочены: TL → TR → BR → BL' : 'Углы уже идут по часовой стрелке');
  });

  els.engineSel.addEventListener('change', () => {
    if (els.engineSel.value === 'lama' && !CAPS.lama) {
      els.engineSel.value = 'opencv';
      toast('warn', CAPS.lama_installed ? 'Веса LaMa не загружены — запустите scripts/download_models.py' : 'LaMa не установлена на сервере (requirements-gpu.txt)');
    }
  });
  els.fmtSel.addEventListener('change', () => {
    els.btnExportLabel.textContent = 'Скачать ' + (els.fmtSel.value === 'jpeg' ? 'JPEG' : 'PNG');
  });

  els.btnCompare.addEventListener('click', () => {
    if (S.view !== 'result' || S.busy) return;
    S.compare = !S.compare;
    els.btnCompare.classList.toggle('active', S.compare);
    drawBase(); updateGates(); updateCursor(); requestUi();
  });
  els.compareBaseSel.addEventListener('change', () => {
    let v = els.compareBaseSel.value === 'cleaned' ? 'cleaned' : 'source';
    if (v === 'cleaned' && !S.cleaned) {
      v = 'source';
      toast('warn', 'Очищенное фото ещё не готово — сравниваю с исходником');
    }
    S.compareBase = v;
    els.compareBaseSel.value = v;
    if (S.compare && S.view === 'result') drawBase();
    requestUi();
  });

  els.btnExport.addEventListener('click', doExport);
  els.btnExport2.addEventListener('click', doExport);
  els.btnCleanDl.addEventListener('click', () => {
    if (!S.sid || !S.cleaned) return;
    const a = document.createElement('a');
    a.href = `/api/v1/s/${S.sid}/export-cleaned`; a.download = '';
    document.body.appendChild(a); a.click(); a.remove();
  });
  document.querySelectorAll('.slot').forEach(s => s.addEventListener('click', () => {
    if (IMG[s.dataset.view]) setView(s.dataset.view);
  }));
}
