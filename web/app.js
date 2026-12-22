(() => {
'use strict';

/* ═══ состояние ═══ */
const S = {
  sid: null, dir: null, srcW: 0, srcH: 0, replW: 0, replH: 0,
  mode: 'mask', tool: 'brush', brushSize: 48, maskOpacity: .5, dilate: 6,
  strokes: [], protectStrokes: [], occluderStrokes: [], redoStrokes: [], strokeSeq: 0, quad: null, view: null,
  cleaned: false, hasRepl: false, hasResult: false,
  hist: { index: 0, total: 0, canUndo: false, canRedo: false },
  epoch: 0,
  params: { color: 70, light: 55, grain: 30, blur: .6, feather: 6, opacity: 100 },
  steps: 24, busy: false, guides: true, compare: false, comparePos: .5,
  hoverCorner: -1, hoverInside: false,
};
const CAPS = { lama: false, cuda: false, comfyui: false, comfyui_model: null };
const IMG = {};
const V = { vw: 0, vh: 0, k: 1, ox: 0, oy: 0, iw: 0, ih: 0 };
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const coarse = matchMedia('(pointer: coarse)').matches;

const $ = id => document.getElementById(id);
const els = {};
['chipLama','chipCuda','chipComfy','chipSession','btnNew','btnExport','btnExportLabel','topProgress',
 'toolBrush','toolEraser','toolProtect','toolOccluder','btnUndo','btnRedo','btnClearMask','btnGuides','btnCompare','stageMeta','viewport',
 'dropzone','dzPick','dzBar','cvBase','cvPaint','cvUi','busy','busyLabel','busyTime','renderDot','viewBadge',
 'filmstrip','btnSourcePick','srcInfo','maskControls','promptControls','shieldHint','engineSel',
 'rngBrush','valBrush','rngDilate','valDilate','rngMaskOp','valMaskOp','btnRunMask',
 'promptText','stepMinus','stepPlus','stepsVal','rngDenoise','valDenoise','seedInput','btnSeed',
 'btnRunPrompt','comfyHint','cleanHistory','btnCleanUndo','btnCleanRedo',
 'replDrop','replThumb','replEmpty','btnReplPick','btnQuadReset',
 'gateHint','replGate','rngColor','valColor','rngLight','valLight','rngGrain','valGrain','rngBlur','valBlur',
 'rngFeather','valFeather','rngOpacity','valOpacity','fmtSel','btnExport2','btnCleanDl','tempNote','btnParamsReset',
 'btnJobCancel',
 'toasts','confirmBox','confirmTitle','confirmText','confirmOk','confirmCancel','fileSource','fileRepl']
 .forEach(id => els[id] = $(id));

const ctxB = els.cvBase.getContext('2d');
const ctxP = els.cvPaint.getContext('2d');
const ctxU = els.cvUi.getContext('2d');
const VIEW_LABEL = { source: 'ИСХОДНИК', cleaned: 'ОЧИЩЕНО', replacement: 'ЗАМЕНА', result: 'РЕЗУЛЬТАТ' };

/* ═══ утилиты ═══ */
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const loadImg = url => new Promise((res, rej) => {
  const i = new Image();
  i.onload = () => res(i);
  i.onerror = () => rej(new Error('Не удалось загрузить изображение'));
  i.src = url;
});
const inflight = new Set();
const LS_SID = 'studio.sid';
function rememberSession(sid) {
  try {
    if (sid) localStorage.setItem(LS_SID, sid);
    else localStorage.removeItem(LS_SID);
  } catch { /* приватный режим / отключённое хранилище */ }
}
async function api(path, body, method = 'POST', opts = {}) {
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
    if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status));
    return j;
  } finally {
    inflight.delete(ctrl);
  }
}
function abortInflight() {
  for (const c of inflight) c.abort();
  inflight.clear();
}
function xhrUpload(url, file, onProg) {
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
let lastErrToast = 0;
function toast(type, msg, action) {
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
const toastErr = m => { const n = Date.now(); if (n - lastErrToast > 1500) { lastErrToast = n; toast('error', m); } };
const wrap = fn => async (...a) => {
  try { await fn(...a); }
  catch (e) { if (e.name !== 'AbortError') toast('error', e.message || String(e)); }
};

let confirmCb = null, confirmFocus = null;
function showConfirm(title, text, okLabel, cb) {
  els.confirmTitle.textContent = title; els.confirmText.textContent = text;
  els.confirmOk.textContent = okLabel; confirmCb = cb;
  confirmFocus = document.activeElement;
  els.confirmBox.hidden = false; els.confirmOk.focus();
}
function hideConfirm() {
  els.confirmBox.hidden = true; confirmCb = null;
  if (confirmFocus && confirmFocus.focus) confirmFocus.focus();
  confirmFocus = null;
}

/* ═══ холсты ═══ */
function sizeCanvases() {
  const r = els.viewport.getBoundingClientRect();
  V.vw = Math.max(60, r.width); V.vh = Math.max(60, r.height);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  for (const [cv, ctx] of [[els.cvBase, ctxB], [els.cvPaint, ctxP], [els.cvUi, ctxU]]) {
    cv.width = Math.round(V.vw * dpr); cv.height = Math.round(V.vh * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  fitView(); replayStrokes(); drawBase();
}
function fitView() {
  const img = IMG[S.view];
  if (!img) { els.stageMeta.textContent = S.sid ? `${S.srcW}×${S.srcH}` : '—'; return; }
  V.iw = img.naturalWidth; V.ih = img.naturalHeight;
  V.k = Math.min((V.vw - 28) / V.iw, (V.vh - 28) / V.ih);
  V.ox = (V.vw - V.iw * V.k) / 2; V.oy = (V.vh - V.ih * V.k) / 2;
  els.stageMeta.textContent = `${V.iw}×${V.ih} · ${Math.round(V.k * 100)}%`;
}
function drawBase() {
  ctxB.clearRect(0, 0, V.vw, V.vh);
  const img = IMG[S.view];
  if (!img) { requestUi(); return; }
  const w = V.iw * V.k, h = V.ih * V.k;
  ctxB.drawImage(img, V.ox, V.oy, w, h);
  if (S.compare && S.view === 'result' && IMG.source) {
    const dx = V.ox + S.comparePos * w;
    ctxB.save(); ctxB.beginPath(); ctxB.rect(0, 0, dx, V.vh); ctxB.clip();
    ctxB.drawImage(IMG.source, V.ox, V.oy, w, h); ctxB.restore();
  }
  requestUi();
}
const paintable = () => S.view === 'source' || S.view === 'cleaned';
const canPaint = () =>
  paintable() || (S.mode === 'shield' && S.view === 'result' && S.tool === 'occluder');
const strokeList = kind =>
  kind === 'protect' ? S.protectStrokes : kind === 'occluder' ? S.occluderStrokes : S.strokes;
function refreshPaintVis() {
  const visible = canPaint();
  els.cvPaint.style.opacity = visible ? (S.mode === 'shield' && S.tool !== 'occluder' ? .28 : 1) : 0;
}
function strokePath(ctx, pts) {
  if (pts.length === 1) {
    ctx.beginPath(); ctx.arc(pts[0][0], pts[0][1], ctx.lineWidth / 2, 0, 7); ctx.fill(); return;
  }
  ctx.beginPath(); ctx.moveTo(pts[0][0], pts[0][1]);
  for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
  ctx.stroke();
}
function drawStrokeLayer(ctx, strokes, color, alpha) {
  ctx.lineCap = ctx.lineJoin = 'round';
  for (const st of strokes) {
    ctx.globalCompositeOperation = st.tool === 'eraser' ? 'destination-out' : 'source-over';
    ctx.globalAlpha = st.tool === 'eraser' ? 1 : alpha;
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.lineWidth = Math.max(1, st.size * V.k);
    strokePath(ctx, st.pts.map(p => [V.ox + p[0] * V.k, V.oy + p[1] * V.k]));
  }
  ctx.globalCompositeOperation = 'source-over'; ctx.globalAlpha = 1;
}
let layerCanvas = null;
function drawOverlay(strokes, color, alpha) {
  if (!strokes.length) return;
  // Отдельный слой на каждую маску, чтобы ластик не стирал соседнюю.
  if (!layerCanvas) layerCanvas = document.createElement('canvas');
  if (layerCanvas.width !== Math.round(V.vw)) layerCanvas.width = Math.round(V.vw);
  if (layerCanvas.height !== Math.round(V.vh)) layerCanvas.height = Math.round(V.vh);
  const lc = layerCanvas.getContext('2d');
  lc.clearRect(0, 0, V.vw, V.vh);
  drawStrokeLayer(lc, strokes, color, alpha);
  ctxP.drawImage(layerCanvas, 0, 0);
}
function replayStrokes() {
  ctxP.clearRect(0, 0, V.vw, V.vh);
  drawStrokeLayer(ctxP, S.strokes, '#FF3D8A', S.maskOpacity);
  drawOverlay(S.protectStrokes, '#22D3EE', .85);
  drawOverlay(S.occluderStrokes, '#34D399', .9);
  requestUi();
}
function strokesDataURL(strokes) {
  // Маска в нативном разрешении исходника (без лимита 2048 из v0.1).
  const w = Math.max(1, S.srcW), h = Math.max(1, S.srcH);
  const layer = document.createElement('canvas'); layer.width = w; layer.height = h;
  const lc = layer.getContext('2d'); lc.lineCap = lc.lineJoin = 'round';
  for (const st of strokes) {
    lc.globalCompositeOperation = st.tool === 'eraser' ? 'destination-out' : 'source-over';
    lc.globalAlpha = 1; lc.strokeStyle = lc.fillStyle = '#fff';
    lc.lineWidth = Math.max(1, st.size);
    strokePath(lc, st.pts);
  }
  const out = document.createElement('canvas'); out.width = w; out.height = h;
  const oc = out.getContext('2d'); oc.fillStyle = '#000'; oc.fillRect(0, 0, w, h);
  oc.drawImage(layer, 0, 0);
  return out.toDataURL('image/png');
}
function maskDataURL() { return strokesDataURL(S.strokes); }
function protectDataURL() { return strokesDataURL(S.protectStrokes); }
function occluderDataURL() { return strokesDataURL(S.occluderStrokes); }

/* ═══ UI-слой: курсор, углы, разделитель — rAF только при изменениях ═══ */
const ptr = { x: 0, y: 0, inside: false };
let uiRaf = 0;
function requestUi() {
  if (!uiRaf) uiRaf = requestAnimationFrame(tickUi);
}
function uiAnimating() {
  // «Марширующие муравьи» нужны только в режиме щита; в остальных режимах
  // рисуем по требованию и не крутим rAF вхолостую.
  return !reduced && S.mode === 'shield' && S.guides && !!S.quad && S.view !== 'replacement';
}
function tickUi(t) {
  uiRaf = 0;
  drawUi(t || 0);
  if (uiAnimating()) requestUi();
}
const quadScreen = () => S.quad.map(q => [V.ox + q[0] * V.iw * V.k, V.oy + q[1] * V.ih * V.k]);
function quadConvex(q) {
  let pos = 0, neg = 0;
  for (let i = 0; i < 4; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % 4], [x3, y3] = q[(i + 2) % 4];
    const cr = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2);
    if (cr > 1e-9) pos++; else if (cr < -1e-9) neg++;
  }
  return pos === 4 || neg === 4;
}
function pointInPoly(x, y, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i], [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function drawUi(t) {
  ctxU.clearRect(0, 0, V.vw, V.vh);
  if (!IMG[S.view]) return;
  if (S.quad && S.view !== 'replacement' && (S.mode === 'shield' || S.hasResult)) {
    const pts = quadScreen();
    if (S.guides) {
      ctxU.save();
      ctxU.strokeStyle = '#FFB020'; ctxU.lineWidth = 1.6;
      ctxU.setLineDash([7, 6]); ctxU.lineDashOffset = (reduced || S.mode !== 'shield') ? 0 : -(t / 45) % 13;
      ctxU.shadowColor = 'rgba(255,176,32,.6)'; ctxU.shadowBlur = 7;
      ctxU.beginPath(); ctxU.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < 4; i++) ctxU.lineTo(pts[i][0], pts[i][1]);
      ctxU.closePath(); ctxU.stroke(); ctxU.restore();
    }
    if (S.mode === 'shield') {
      pts.forEach(([x, y], i) => {
        const r = i === S.hoverCorner ? 9 : 6.5;
        ctxU.save();
        ctxU.shadowColor = 'rgba(255,176,32,.8)'; ctxU.shadowBlur = 10;
        ctxU.fillStyle = '#0B0E14'; ctxU.strokeStyle = i === S.hoverCorner ? '#FF3D8A' : '#FFB020';
        ctxU.lineWidth = 2.4;
        ctxU.beginPath(); ctxU.arc(x, y, r, 0, 7); ctxU.fill(); ctxU.stroke();
        ctxU.restore();
      });
    }
  }
  if (S.compare && S.view === 'result') {
    const dx = V.ox + S.comparePos * V.iw * V.k;
    ctxU.save();
    ctxU.strokeStyle = '#22D3EE'; ctxU.lineWidth = 2; ctxU.shadowColor = 'rgba(34,211,238,.7)'; ctxU.shadowBlur = 8;
    ctxU.beginPath(); ctxU.moveTo(dx, V.oy); ctxU.lineTo(dx, V.oy + V.ih * V.k); ctxU.stroke();
    const cy = V.oy + V.ih * V.k / 2;
    ctxU.fillStyle = '#0B0E14';
    ctxU.beginPath(); ctxU.arc(dx, cy, 13, 0, 7); ctxU.fill(); ctxU.stroke();
    ctxU.fillStyle = '#22D3EE'; ctxU.font = '700 11px Manrope'; ctxU.textAlign = 'center'; ctxU.textBaseline = 'middle';
    ctxU.fillText('‹›', dx, cy);
    ctxU.font = '600 10px "JetBrains Mono"';
    ctxU.fillText('ДО', dx - 26, V.oy + 14); ctxU.fillText('ПОСЛЕ', dx + 32, V.oy + 14);
    ctxU.restore();
  }
  if (ptr.inside && !S.busy && S.mode !== 'shield' && paintable()) {
    const r = Math.max(2, S.brushSize * V.k / 2);
    ctxU.save();
    ctxU.strokeStyle = S.tool === 'eraser' ? '#22D3EE' : '#FF3D8A';
    ctxU.lineWidth = 1.4; ctxU.setLineDash(S.tool === 'eraser' ? [4, 4] : []);
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, r, 0, 7); ctxU.stroke();
    ctxU.fillStyle = ctxU.strokeStyle;
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, 1.6, 0, 7); ctxU.fill();
    ctxU.restore();
  }
}
requestUi();

/* ═══ виды и режимы ═══ */
function setView(v) {
  S.view = v;
  if (v !== 'result') { S.compare = false; els.btnCompare.classList.remove('active'); }
  fitView(); drawBase(); refreshPaintVis();
  els.viewBadge.hidden = !v;
  if (v) {
    els.viewBadge.textContent = VIEW_LABEL[v];
    els.viewBadge.className = 'viewbadge mono v-' + v;
  }
  document.querySelectorAll('.slot').forEach(s => s.classList.toggle('active', s.dataset.view === v));
  els.btnCompare.disabled = !(v === 'result' && S.hasResult);
  updateGates(); requestUi();
}
function setMode(m) {
  S.mode = m;
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.mode === m));
  els.maskControls.hidden = m !== 'mask';
  els.promptControls.hidden = m !== 'prompt';
  els.shieldHint.hidden = m !== 'shield';
  refreshPaintVis(); updateCursor(); updateGates(); requestUi();
}
function setTool(t) {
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
function setSlot(view, url) {
  const slot = document.querySelector(`.slot[data-view="${view}"]`);
  const img = slot.querySelector('img');
  if (url) { img.src = url; slot.classList.add('has'); slot.disabled = false; }
  else { img.removeAttribute('src'); slot.classList.remove('has', 'active'); slot.disabled = true; }
}
function updateGates() {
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
  els.btnExport.disabled = els.btnExport2.disabled = !(S.hasResult && S.quad && S.hasRepl && idle && !exportBusy);
  els.btnCleanDl.disabled = !S.cleaned;
  els.cleanHistory.hidden = !(S.hist.total > 0);
  els.btnCleanUndo.disabled = !(S.hist.canUndo && idle);
  els.btnCleanRedo.disabled = !(S.hist.canRedo && idle);
  els.btnQuadReset.disabled = !S.hasRepl || !idle;
  els.btnNew.disabled = !idle;
  els.btnSourcePick.disabled = !idle;
  els.btnReplPick.disabled = !idle;
  els.replDrop.classList.toggle('disabled', !idle);
  els.replGate.classList.toggle('off', !S.hasRepl);
  els.gateHint.hidden = S.hasRepl;
  els.btnExportLabel.textContent = exportBusy
    ? 'Готовлю файл…'
    : 'Скачать ' + (els.fmtSel.value === 'jpeg' ? 'JPEG' : 'PNG');
  requestUi();
}
function updateCursor() {
  let c = 'default';
  if (S.busy) c = 'wait';
  else if (S.mode === 'shield' && S.tool === 'occluder' && S.view === 'result') c = 'none';
  else if (S.mode === 'shield' && S.quad && S.view !== 'replacement')
    c = S.hoverCorner >= 0 ? 'grab' : (S.hoverInside ? 'move' : 'default');
  else if (canPaint()) c = 'none';
  else if (S.compare && S.view === 'result') c = 'ew-resize';
  els.cvUi.style.cursor = c;
}
function flash() {
  els.viewport.classList.remove('flash'); void els.viewport.offsetWidth;
  els.viewport.classList.add('flash');
}

/* ═══ busy ═══ */
let busyTimer = null, busyT0 = 0;
function setBusy(on, label) {
  S.busy = on;
  els.busy.hidden = !on;
  els.topProgress.classList.toggle('run', on);
  if (on) {
    els.busyLabel.textContent = label; busyT0 = performance.now();
    busyTimer = setInterval(() => {
      els.busyTime.textContent = ((performance.now() - busyT0) / 1000).toFixed(1) + ' с';
    }, 100);
  } else { clearInterval(busyTimer); busyTimer = null; }
  updateGates(); updateCursor(); requestUi();
}

/* ═══ фоновые задачи: прогресс и отмена ═══ */
let jobCancelId = null;
async function pollJob(id, epoch, sid) {
  for (;;) {
    if (epoch !== S.epoch || sid !== S.sid) return null;
    const j = await api(`/api/v1/jobs/${id}`, null, 'GET');
    if (epoch !== S.epoch || sid !== S.sid) return null;
    if (j.status === 'done') return j.result;
    if (j.status === 'error') throw new Error(j.error || 'Задача завершилась ошибкой');
    if (j.status === 'cancelled') throw new Error('Задача отменена');
    if (j.status === 'queued') {
      els.busyLabel.textContent = 'В очереди' + (j.queue_position ? ` · позиция ${j.queue_position}` : '') + '…';
    } else if (j.stage) {
      els.busyLabel.textContent = j.stage + (j.progress ? ` · ${Math.round(j.progress)}%` : '');
    }
    await new Promise(r => setTimeout(r, 400));
  }
}
async function runJob(path, body, label) {
  const epoch = S.epoch, sid = S.sid;
  cancelCompose();
  setBusy(true, label);
  try {
    const job = await api(path, body);
    jobCancelId = job.id;
    els.btnJobCancel.hidden = false;
    return await pollJob(job.id, epoch, sid);
  } finally {
    jobCancelId = null;
    els.btnJobCancel.hidden = true;
    if (epoch === S.epoch) setBusy(false);
  }
}
els.btnJobCancel.addEventListener('click', wrap(async () => {
  if (!jobCancelId) return;
  els.btnJobCancel.disabled = true;
  try { await api(`/api/v1/jobs/${jobCancelId}/cancel`); }
  finally { els.btnJobCancel.disabled = false; }
}));

/* ═══ загрузка файлов ═══ */
const FILE_MIME = /^image\/(jpeg|png|webp)$/i;
const FILE_EXT = /\.(jpe?g|png|webp)$/i;
function fileAllowed(f) {
  if (!f) return false;
  if (FILE_MIME.test(f.type || '')) return true;
  return (!f.type || f.type === 'application/octet-stream') && FILE_EXT.test(f.name || '');
}
function checkFile(f) {
  if (!f) return false;
  if (!fileAllowed(f)) { toast('error', 'Нужен файл JPG, PNG или WebP'); return false; }
  if (f.size > 40 * 1024 * 1024) { toast('error', 'Файл больше 40 МБ'); return false; }
  return true;
}
let uploadSeq = 0;
const uploadSource = wrap(async f => {
  if (S.busy) { toast('warn', 'Дождитесь завершения операции'); return; }
  if (!checkFile(f)) return;
  const seq = ++uploadSeq;
  els.dzBar.style.width = '4%';
  const j = await xhrUpload('/api/v1/s', f, p => els.dzBar.style.width = (p * 100).toFixed(0) + '%');
  if (seq !== uploadSeq) return;
  resetState(false);
  S.sid = j.sid; S.dir = j.dir; S.srcW = j.width; S.srcH = j.height;
  rememberSession(S.sid);
  IMG.source = await loadImg(j.url);
  els.dropzone.style.display = 'none';
  els.chipSession.hidden = false; els.chipSession.textContent = j.dir;
  els.srcInfo.textContent = `${j.width}×${j.height}`;
  els.tempNote.textContent = 'temp/' + j.dir;
  setSlot('source', j.url);
  sizeCanvases(); setView('source'); setMode('mask');
  toast('success', `Фото загружено · сессия ${j.dir}`);
  els.dzBar.style.width = '0';
});
const uploadRepl = wrap(async f => {
  if (!S.sid) { toast('warn', 'Сначала загрузите исходное фото щита'); return; }
  if (S.busy) { toast('warn', 'Дождитесь завершения операции'); return; }
  if (!checkFile(f)) return;
  const seq = ++uploadSeq, sid = S.sid, epoch = S.epoch;
  cancelCompose();
  els.topProgress.style.width = '6%';
  const j = await xhrUpload(`/api/v1/s/${sid}/repl`, f, p => els.topProgress.style.width = (p * 100).toFixed(0) + '%');
  if (seq !== uploadSeq || sid !== S.sid || epoch !== S.epoch) return;
  S.replW = j.width; S.replH = j.height; S.hasRepl = true;
  IMG.replacement = await loadImg(j.url);
  if (seq !== uploadSeq || sid !== S.sid || epoch !== S.epoch) return;
  els.replThumb.src = j.url; els.replThumb.hidden = false; els.replEmpty.style.display = 'none';
  setSlot('replacement', j.url);
  initQuad(); setMode('shield');
  els.topProgress.style.width = '0';
  toast('success', 'Фото замены загружено — тяните углы на щит');
  updateGates(); scheduleCompose();
});
function initQuad() {
  const ar = (S.replH / S.replW) * (S.srcW / S.srcH);
  let w = .62, h = w * ar;
  if (h > .7) { h = .7; w = h / ar; }
  S.quad = [[.5 - w / 2, .5 - h / 2], [.5 + w / 2, .5 - h / 2], [.5 + w / 2, .5 + h / 2], [.5 - w / 2, .5 + h / 2]];
}

/* ═══ композитинг (живой предпросмотр) ═══ */
let composeTimer = 0, lastCompose = 0, reqSeq = 0, composeBusy = false, composePending = false, composeAbort = null;
let exportBusy = false;
function cancelCompose() {
  clearTimeout(composeTimer); composeTimer = 0;
  composePending = false; composeBusy = false;
  reqSeq++;
  if (composeAbort) { composeAbort.abort(); composeAbort = null; }
  els.renderDot.hidden = true;
}
function scheduleCompose() {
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
    setSlot('result', j.url);
    setView('result'); flash(); updateGates();
  } catch (e) {
    if (e.name !== 'AbortError' && seq === reqSeq && epoch === S.epoch) toastErr(e.message);
  } finally {
    if (epoch === S.epoch) {
      if (seq === reqSeq) { composeBusy = false; composeAbort = null; }
      if (composePending) doCompose();
      else if (!composeBusy) els.renderDot.hidden = true;
    }
  }
}

/* ═══ удаление объектов и история очистки ═══ */
function applyHistory(j) {
  S.hist = {
    index: Number.isFinite(j.index) ? j.index : S.hist.index,
    total: Number.isFinite(j.total) ? j.total : S.hist.total,
    canUndo: !!j.can_undo, canRedo: !!j.can_redo,
  };
  updateGates();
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
  if (!j || epoch !== S.epoch || sid !== S.sid) return;
  IMG.cleaned = await loadImg(j.url);
  if (epoch !== S.epoch || sid !== S.sid) return;
  S.cleaned = true; S.strokes = []; S.protectStrokes = []; S.redoStrokes = []; replayStrokes();
  applyHistory(j);
  setSlot('cleaned', j.url); setView('cleaned');
  toast('success', `Готово за ${(j.ms / 1000).toFixed(1)} с · ${j.engine === 'lama' ? 'LaMa' : 'OpenCV'}`);
  if (j.note) toast('warn', j.note);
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
  if (!j || epoch !== S.epoch || sid !== S.sid) return;
  IMG.cleaned = await loadImg(j.url);
  if (epoch !== S.epoch || sid !== S.sid) return;
  S.cleaned = true; S.strokes = []; S.protectStrokes = []; S.redoStrokes = []; replayStrokes();
  applyHistory(j);
  setSlot('cleaned', j.url); setView('cleaned');
  toast('success', `ComfyUI готово за ${(j.ms / 1000).toFixed(0)} с`);
  if (j.note) toast('warn', j.note);
  if (S.hasRepl) scheduleCompose();
});
const cleanStep = wrap(async kind => {
  if (!S.sid || S.busy) return;
  const epoch = S.epoch, sid = S.sid;
  cancelCompose();
  setBusy(true, kind === 'undo' ? 'Отменяю очистку…' : 'Возвращаю очистку…');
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
    if (S.hasRepl) scheduleCompose();
    toast('info', kind === 'undo' ? 'Очистка отменена' : 'Очистка возвращена');
  } finally { if (epoch === S.epoch) setBusy(false); }
});

/* ═══ указатель: маска / углы / разделитель ═══ */
let drag = null;
const toImg = e => {
  const r = els.cvUi.getBoundingClientRect();
  const x = e.clientX - r.left, y = e.clientY - r.top;
  return { x, y, ix: (x - V.ox) / V.k, iy: (y - V.oy) / V.k,
           nx: (x - V.ox) / (V.iw * V.k), ny: (y - V.oy) / (V.ih * V.k) };
};
els.cvUi.addEventListener('contextmenu', e => e.preventDefault());
function startPaint(e, p) {
  const kind = S.tool === 'protect' ? 'protect' : S.tool === 'occluder' ? 'occluder' : 'mask';
  const list = strokeList(kind);
  const eraser = e.button === 2 || (kind === 'mask' && S.tool === 'eraser');
  S.redoStrokes = [];
  list.push({
    tool: eraser ? 'eraser' : 'brush',
    size: S.brushSize, pts: [[p.ix, p.iy]], seq: ++S.strokeSeq,
  });
  drag = { type: 'paint', id: e.pointerId, list };
  replayStrokes(); updateGates();
}
els.cvUi.addEventListener('pointerdown', e => {
  if (S.busy || !IMG[S.view] || drag) return;
  const p = toImg(e);
  els.cvUi.setPointerCapture(e.pointerId);
  if (S.compare && S.view === 'result') {
    const dx = V.ox + S.comparePos * V.iw * V.k;
    if (Math.abs(p.x - dx) < 22) { drag = { type: 'divider', id: e.pointerId }; return; }
  }
  if (S.mode === 'shield' && S.tool === 'occluder' && S.view === 'result') {
    startPaint(e, p);
    return;
  }
  if (S.mode === 'shield' && S.quad && S.view !== 'replacement') {
    const pts = quadScreen(), hitR = coarse ? 24 : 13;
    for (let i = 0; i < 4; i++)
      if (Math.hypot(p.x - pts[i][0], p.y - pts[i][1]) < hitR) { drag = { type: 'corner', i, id: e.pointerId }; return; }
    if (pointInPoly(p.x, p.y, pts)) { drag = { type: 'move', id: e.pointerId, last: p }; return; }
  }
  if (canPaint()) startPaint(e, p);
});
els.cvUi.addEventListener('pointermove', e => {
  const p = toImg(e);
  ptr.x = p.x; ptr.y = p.y; ptr.inside = true;
  if (!drag) {
    S.hoverCorner = -1; S.hoverInside = false;
    if (S.mode === 'shield' && S.quad && S.view !== 'replacement') {
      const pts = quadScreen(), hitR = coarse ? 24 : 13;
      for (let i = 0; i < 4; i++)
        if (Math.hypot(p.x - pts[i][0], p.y - pts[i][1]) < hitR) { S.hoverCorner = i; break; }
      S.hoverInside = S.hoverCorner < 0 && pointInPoly(p.x, p.y, pts);
    }
    updateCursor(); return;
  }
  if (e.pointerId !== drag.id) return;
  if (drag.type === 'paint') {
    const st = drag.list[drag.list.length - 1];
    const last = st.pts[st.pts.length - 1];
    if (Math.hypot(p.ix - last[0], p.iy - last[1]) > 1.2) { st.pts.push([p.ix, p.iy]); replayStrokes(); }
  } else if (drag.type === 'corner') {
    const q = S.quad.slice();
    q[drag.i] = [clamp(p.nx, -.6, 1.6), clamp(p.ny, -.6, 1.6)];
    if (quadConvex(q)) { S.quad = q; scheduleCompose(); }
  } else if (drag.type === 'move') {
    const dx = p.nx - drag.last.nx, dy = p.ny - drag.last.ny;
    S.quad = S.quad.map(q => [clamp(q[0] + dx, -.6, 1.6), clamp(q[1] + dy, -.6, 1.6)]);
    drag.last = p; scheduleCompose();
  } else if (drag.type === 'divider') {
    S.comparePos = clamp(p.nx, .02, .98); drawBase();
  }
});
function endDrag(e) {
  if (!drag || (e && e.pointerId !== drag.id)) return;
  const was = drag.type; drag = null;
  if (was === 'paint') updateGates();
  if (was === 'corner' || was === 'move') scheduleCompose();
  if (was === 'paint' && S.tool === 'occluder') scheduleCompose();
  updateCursor();
}
els.cvUi.addEventListener('pointerup', endDrag);
els.cvUi.addEventListener('pointercancel', endDrag);
els.cvUi.addEventListener('pointerleave', () => { ptr.inside = false; });

/* ═══ слайдеры ═══ */
function paintTrack(input) {
  const p = (input.value - input.min) / (input.max - input.min) * 100;
  input.style.setProperty('--p', p + '%');
}
function bindRange(input, out, fmt, onChange) {
  const h = () => { paintTrack(input); if (out) out.textContent = fmt(+input.value); onChange(+input.value); };
  input.addEventListener('input', h); paintTrack(input); if (out) out.textContent = fmt(+input.value);
}
bindRange(els.rngBrush, els.valBrush, v => v + ' px', v => S.brushSize = v);
bindRange(els.rngDilate, els.valDilate, v => v + ' px', v => S.dilate = v);
bindRange(els.rngMaskOp, els.valMaskOp, v => v + '%', v => { S.maskOpacity = v / 100; replayStrokes(); });
bindRange(els.rngDenoise, els.valDenoise, v => v + '%', () => {});
[['rngColor','valColor','color',v=>v+'%'],['rngLight','valLight','light',v=>v+'%'],
 ['rngGrain','valGrain','grain',v=>v+'%'],['rngBlur','valBlur','blur',v=>v.toFixed(1)+' px'],
 ['rngFeather','valFeather','feather',v=>v+' px'],['rngOpacity','valOpacity','opacity',v=>v+'%']]
 .forEach(([rid, oid, key, fmt]) =>
   bindRange(els[rid], els[oid], fmt, v => { S.params[key] = v; scheduleCompose(); }));

els.btnParamsReset.addEventListener('click', () => {
  const def = { color: 70, light: 55, grain: 30, blur: .6, feather: 6, opacity: 100 };
  [['rngColor', 'color'], ['rngLight', 'light'], ['rngGrain', 'grain'],
   ['rngBlur', 'blur'], ['rngFeather', 'feather'], ['rngOpacity', 'opacity']]
    .forEach(([id, key]) => { els[id].value = def[key]; els[id].dispatchEvent(new Event('input')); });
  toast('info', 'Параметры замены сброшены');
});

/* ═══ прочие контролы ═══ */
function undoStroke() {
  if (S.busy) return;
  let best = null;
  for (const kind of ['mask', 'protect', 'occluder']) {
    const list = strokeList(kind), st = list[list.length - 1];
    if (st && (!best || st.seq > best.st.seq)) best = { kind, st };
  }
  if (!best) return;
  strokeList(best.kind).pop();
  S.redoStrokes.push(best);
  replayStrokes(); updateGates();
}
function redoStroke() {
  if (S.busy || !S.redoStrokes.length) return;
  const { kind, st } = S.redoStrokes.pop();
  strokeList(kind).push(st);
  replayStrokes(); updateGates();
}
document.querySelectorAll('.tab').forEach(t => t.addEventListener('click', () => setMode(t.dataset.mode)));
els.toolBrush.addEventListener('click', () => setTool('brush'));
els.toolEraser.addEventListener('click', () => setTool('eraser'));
els.toolProtect.addEventListener('click', () => setTool('protect'));
els.toolOccluder.addEventListener('click', () => setTool('occluder'));
els.btnUndo.addEventListener('click', undoStroke);
els.btnRedo.addEventListener('click', redoStroke);
els.btnClearMask.addEventListener('click', () => {
  S.strokes = []; S.protectStrokes = []; S.occluderStrokes = []; S.redoStrokes = [];
  replayStrokes(); updateGates();
});
els.btnGuides.addEventListener('click', () => { S.guides = !S.guides; els.btnGuides.classList.toggle('active', S.guides); });
els.btnCompare.addEventListener('click', () => {
  if (S.view !== 'result') return;
  S.compare = !S.compare; els.btnCompare.classList.toggle('active', S.compare); drawBase(); updateCursor();
});
els.btnRunMask.addEventListener('click', runMask);
els.btnRunPrompt.addEventListener('click', runPrompt);
els.btnCleanUndo.addEventListener('click', () => cleanStep('undo'));
els.btnCleanRedo.addEventListener('click', () => cleanStep('redo'));
els.promptText.addEventListener('input', updateGates);
els.stepMinus.addEventListener('click', () => { S.steps = clamp(S.steps - 2, 4, 60); els.stepsVal.textContent = S.steps; });
els.stepPlus.addEventListener('click', () => { S.steps = clamp(S.steps + 2, 4, 60); els.stepsVal.textContent = S.steps; });
const rollSeed = () => els.seedInput.value = Math.floor(Math.random() * 4294967295);
els.btnSeed.addEventListener('click', rollSeed);
els.btnQuadReset.addEventListener('click', () => { initQuad(); scheduleCompose(); toast('info', 'Углы сброшены по центру'); });
els.engineSel.addEventListener('change', () => {
  if (els.engineSel.value === 'lama' && !CAPS.lama) {
    els.engineSel.value = 'opencv';
    toast('warn', CAPS.lama_installed ? 'Веса LaMa не загружены — запустите scripts/download_models.py' : 'LaMa не установлена на сервере (requirements-gpu.txt)');
  }
});
els.fmtSel.addEventListener('change', () => {
  els.btnExportLabel.textContent = 'Скачать ' + (els.fmtSel.value === 'jpeg' ? 'JPEG' : 'PNG');
});
function downloadBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = name || 'shield.png';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}
function filenameFrom(r, fallback) {
  const cd = r.headers.get('content-disposition') || '';
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  return m ? decodeURIComponent(m[1]) : fallback;
}
/* Экспорт — stateless POST: сервер рендерит именно текущие quad/params,
   а не «последнее сохранённое» состояние сессии. */
const doExport = wrap(async () => {
  if (!S.hasResult || !S.quad || !S.hasRepl || exportBusy || S.busy) return;
  const epoch = S.epoch, sid = S.sid, fmt = els.fmtSel.value;
  exportBusy = true; updateGates();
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
    exportBusy = false; updateGates();
  }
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

/* ═══ файлы: кнопки, drag&drop, буфер ═══ */
els.dzPick.addEventListener('click', () => els.fileSource.click());
els.btnSourcePick.addEventListener('click', () => els.fileSource.click());
els.btnReplPick.addEventListener('click', () => els.fileRepl.click());
els.replDrop.addEventListener('click', () => els.fileRepl.click());
els.replDrop.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); els.fileRepl.click(); } });
els.fileSource.addEventListener('change', () => { uploadSource(els.fileSource.files[0]); els.fileSource.value = ''; });
els.fileRepl.addEventListener('change', () => { uploadRepl(els.fileRepl.files[0]); els.fileRepl.value = ''; });

function dnd(el, onFile, cls) {
  let depth = 0;
  el.addEventListener('dragenter', e => { e.preventDefault(); depth++; el.classList.add(cls); });
  el.addEventListener('dragover', e => e.preventDefault());
  el.addEventListener('dragleave', () => { if (--depth <= 0) { depth = 0; el.classList.remove(cls); } });
  el.addEventListener('drop', e => {
    e.preventDefault(); depth = 0; el.classList.remove(cls);
    const f = [...(e.dataTransfer?.files || [])].find(f => /^image\//.test(f.type));
    if (f) onFile(f, e); else toast('warn', 'В перетащенном нет изображения');
  });
}
dnd(els.viewport, (f, e) => {
  if (S.sid && (S.mode === 'shield' || e.shiftKey)) { uploadRepl(f); toast('info', 'Загружено как фото замены'); }
  else uploadSource(f);
}, 'drag');
dnd(els.replDrop, f => uploadRepl(f), 'drag');

window.addEventListener('paste', e => {
  const item = [...(e.clipboardData?.items || [])].find(i => i.type.startsWith('image/'));
  if (!item) return;
  e.preventDefault();
  const f = item.getAsFile();
  if (S.sid && S.mode === 'shield') { uploadRepl(f); toast('info', 'Фото из буфера → замена'); }
  else uploadSource(f);
});

/* ═══ клавиатура ═══ */
window.addEventListener('keydown', e => {
  if (!els.confirmBox.hidden) {
    if (e.key === 'Escape') { e.preventDefault(); hideConfirm(); return; }
    if (e.key === 'Tab') {
      const f = [els.confirmCancel, els.confirmOk];
      const i = f.indexOf(document.activeElement);
      e.preventDefault();
      f[(i + (e.shiftKey ? -1 : 1) + f.length) % f.length].focus();
      return;
    }
    if (e.key === 'Enter' && confirmCb) { e.preventDefault(); const cb = confirmCb; hideConfirm(); cb(); }
    return;
  }
  if (e.target.closest('input,textarea,select')) return;
  const mod = e.ctrlKey || e.metaKey;
  const key = e.key.toLowerCase();
  if (mod && key === 'z') {
    e.preventDefault();
    if (e.shiftKey) redoStroke(); else undoStroke();
    return;
  }
  if (mod && key === 'y') { e.preventDefault(); redoStroke(); return; }
  const k = e.key.toLowerCase();
  if (k === 'b' || k === 'и') setTool('brush');
  if (k === 'e' || k === 'у') setTool('eraser');
  if (k === 'p' || k === 'з') setTool('protect');
  if (k === 'o' || k === 'щ') setTool('occluder');
  if (e.key === '[' || e.key === ']') {
    els.rngBrush.value = clamp(+els.rngBrush.value + (e.key === ']' ? 6 : -6), 4, 200);
    els.rngBrush.dispatchEvent(new Event('input'));
  }
});

/* ═══ новая сессия ═══ */
function resetState(full) {
  if (jobCancelId) {
    fetch(`/api/v1/jobs/${jobCancelId}/cancel`, { method: 'POST' }).catch(() => {});
    jobCancelId = null;
  }
  els.btnJobCancel.hidden = true;
  S.epoch++;
  abortInflight();
  cancelCompose();
  setBusy(false);
  exportBusy = false;
  S.sid = S.dir = null; S.srcW = S.srcH = S.replW = S.replH = 0;
  S.strokes = []; S.protectStrokes = []; S.occluderStrokes = []; S.redoStrokes = []; S.quad = null;
  S.cleaned = S.hasRepl = S.hasResult = false;
  S.hist = { index: 0, total: 0, canUndo: false, canRedo: false };
  S.compare = false; S.hoverCorner = -1; S.hoverInside = false;
  for (const k of Object.keys(IMG)) delete IMG[k];
  ['source', 'cleaned', 'replacement', 'result'].forEach(v => setSlot(v, null));
  els.replThumb.hidden = true; els.replThumb.removeAttribute('src');
  els.replEmpty.style.display = '';
  els.chipSession.hidden = true; els.srcInfo.textContent = '—';
  els.tempNote.textContent = 'Сессии сохраняются в temp/<дата-время>';
  els.btnCompare.classList.remove('active');
  if (full) {
    rememberSession(null);
    S.params = { color: 70, light: 55, grain: 30, blur: .6, feather: 6, opacity: 100 };
    [['rngColor', 70], ['rngLight', 55], ['rngGrain', 30], ['rngBlur', .6], ['rngFeather', 6], ['rngOpacity', 100]]
      .forEach(([id, v]) => { els[id].value = v; els[id].dispatchEvent(new Event('input')); });
    els.promptText.value = ''; S.steps = 24; els.stepsVal.textContent = 24; rollSeed();
    els.dropzone.style.display = '';
    setMode('mask'); setTool('brush');
  }
  setView(null); replayStrokes(); updateGates();
}
els.btnNew.addEventListener('click', () => {
  if (!S.sid) { toast('info', 'Сессия ещё не начата — просто загрузите фото'); return; }
  showConfirm('Начать новую сессию?',
    `Файлы текущей сессии останутся на диске: temp/${S.dir}`, 'Создать', () => {
      resetState(true); toast('success', 'Новая сессия — загрузите фото щита');
    });
});
els.confirmOk.addEventListener('click', () => { const cb = confirmCb; hideConfirm(); if (cb) cb(); });
els.confirmCancel.addEventListener('click', hideConfirm);
els.confirmBox.addEventListener('click', e => { if (e.target === els.confirmBox) hideConfirm(); });

/* ═══ возможности сервера ═══ */
const applyCaps = wrap(async (force) => {
  const j = await api('/api/v1/caps' + (force ? '?force=1' : ''), null, 'GET');
  Object.assign(CAPS, j);
  els.chipLama.className = 'chip ' + (j.lama ? 'ok' : 'off');
  els.chipLama.title = j.lama ? 'LaMa готова' : (j.lama_installed ? 'Веса LaMa не загружены — scripts/download_models.py' : 'LaMa не установлена (requirements-gpu.txt)');
  els.chipCuda.className = 'chip ' + (j.cuda ? 'ok' : 'off');
  els.chipComfy.className = 'chip ' + (j.comfyui ? 'ok' : 'off');
  els.chipComfy.title = j.comfyui ? ('ComfyUI: ' + (j.comfyui_model || 'модель не найдена')) : ('Недоступен: ' + j.comfyui_url);
  els.engineSel.querySelector('option[value="lama"]').disabled = !j.lama;
  if (!j.lama && els.engineSel.value === 'lama') els.engineSel.value = 'opencv';
  const hint = (parts) => {
    els.comfyHint.replaceChildren(...parts.map(p =>
      typeof p === 'string' ? document.createTextNode(p) : Object.assign(document.createElement(p.tag), { textContent: p.text })));
  };
  if (j.comfyui) {
    hint(['ComfyUI подключён · модель: ', { tag: 'b', text: j.comfyui_model || '—' }, '. Маска уточняет область.']);
  } else {
    hint(['Нужен запущенный ComfyUI (env ', { tag: 'b', text: 'COMFYUI_URL' }, '). Режим маски работает без него.']);
  }
  updateGates();
  if (force) toast('info', `LaMa: ${j.lama ? 'да' : 'нет'} · CUDA: ${j.cuda ? 'да' : 'нет'} · ComfyUI: ${j.comfyui ? 'да' : 'нет'}`);
});
[els.chipLama, els.chipCuda, els.chipComfy].forEach(c => c.addEventListener('click', () => applyCaps(true)));

/* ═══ восстановление последней сессии ═══ */
function syncParamInputs() {
  [['rngColor', 'color'], ['rngLight', 'light'], ['rngGrain', 'grain'], ['rngBlur', 'blur'],
   ['rngFeather', 'feather'], ['rngOpacity', 'opacity']]
    .forEach(([id, key]) => {
      const v = S.params[key];
      if (Number.isFinite(v)) { els[id].value = v; els[id].dispatchEvent(new Event('input')); }
    });
}
const restoreSession = wrap(async () => {
  let sid = null;
  try { sid = localStorage.getItem(LS_SID); } catch { /* нет хранилища */ }
  if (!sid || S.sid) return;
  let st;
  try { st = await api(`/api/v1/s/${sid}`, null, 'GET'); }
  catch { rememberSession(null); return; }
  if (S.sid) return;
  const files = st.files || {};
  if (!files['source.png']) { rememberSession(null); return; }
  resetState(false);
  S.sid = sid; S.dir = sid;
  IMG.source = await loadImg(files['source.png']);
  S.srcW = IMG.source.naturalWidth; S.srcH = IMG.source.naturalHeight;
  els.dropzone.style.display = 'none';
  els.chipSession.hidden = false; els.chipSession.textContent = sid;
  els.srcInfo.textContent = `${S.srcW}×${S.srcH}`;
  els.tempNote.textContent = 'temp/' + sid;
  setSlot('source', files['source.png']);
  if (files['replacement.png']) {
    IMG.replacement = await loadImg(files['replacement.png']);
    S.replW = IMG.replacement.naturalWidth; S.replH = IMG.replacement.naturalHeight;
    S.hasRepl = true;
    els.replThumb.src = files['replacement.png']; els.replThumb.hidden = false; els.replEmpty.style.display = 'none';
    setSlot('replacement', files['replacement.png']);
  }
  if (files['cleaned.png']) {
    IMG.cleaned = await loadImg(files['cleaned.png']); S.cleaned = true; setSlot('cleaned', files['cleaned.png']);
  }
  if (files['preview.jpg']) {
    IMG.result = await loadImg(files['preview.jpg']); S.hasResult = true; setSlot('result', files['preview.jpg']);
  }
  if (st.quad) S.quad = st.quad;
  if (st.params) { Object.assign(S.params, st.params); syncParamInputs(); }
  if (st.history) applyHistory(st.history);
  if (S.hasRepl) { if (!S.quad) initQuad(); setMode('shield'); }
  sizeCanvases();
  setView(files['cleaned.png'] ? 'cleaned' : 'source');
  toast('info', 'Сессия восстановлена: ' + sid);
  if (S.hasRepl && S.quad) scheduleCompose();
});

/* ═══ старт ═══ */
new ResizeObserver(() => sizeCanvases()).observe(els.viewport);
window.addEventListener('resize', sizeCanvases);
rollSeed();
sizeCanvases();
setMode('mask');
updateGates();
applyCaps(false).catch(() => toast('warn', 'Сервер не отвечает — обновите страницу'));
restoreSession();
})();
