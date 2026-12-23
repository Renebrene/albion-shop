(() => {
'use strict';

/* ═══ состояние ═══ */
const PARAM_DEFAULTS = Object.freeze({
  color: 0, light: 55, grain: 30, blur: .6, feather: 6, opacity: 100, stats: 'shield',
});
const PARAM_SPECS = [
  ['rngColor', 'valColor', 'color', v => v + '%'],
  ['rngLight', 'valLight', 'light', v => v + '%'],
  ['rngGrain', 'valGrain', 'grain', v => v + '%'],
  ['rngBlur', 'valBlur', 'blur', v => v.toFixed(1) + ' px'],
  ['rngFeather', 'valFeather', 'feather', v => v + ' px'],
  ['rngOpacity', 'valOpacity', 'opacity', v => v + '%'],
];
const cloneParams = p => ({ ...PARAM_DEFAULTS, ...(p || {}) });

const S = {
  sid: null, dir: null, srcW: 0, srcH: 0, replW: 0, replH: 0,
  mode: 'mask', tool: 'brush', brushSize: 48, maskOpacity: .5, dilate: 6,
  strokes: [], protectStrokes: [], occluderStrokes: [], redoStrokes: [], strokeSeq: 0, quad: null, view: null,
  cleaned: false, hasRepl: false, hasResult: false,
  hist: { index: 0, total: 0, canUndo: false, canRedo: false, entries: [] },
  epoch: 0,
  params: cloneParams(),
  presets: {}, paramUndo: [], paramRedo: [],
  steps: 24, busy: false, guides: true, compare: false, comparePos: .5, compareBase: 'source',
  activeCorner: 0, quadError: null,
  hoverCorner: -1, hoverInside: false,
};
const CAPS = { lama: false, cuda: false, comfyui: false, comfyui_model: null };
const IMG = {};
const V = { vw: 0, vh: 0, k: 1, ox: 0, oy: 0, iw: 0, ih: 0 };
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
const coarse = matchMedia('(pointer: coarse)').matches;

const $ = id => document.getElementById(id);
const els = {};
['chipLama','chipCuda','chipComfy','chipSession','btnHelp','btnNew','btnExport','btnExportLabel','topProgress',
 'toolBrush','toolEraser','toolProtect','toolOccluder','btnUndo','btnRedo','btnClearMask','btnGuides','btnCompare','stageMeta','viewport',
 'dropzone','dzPick','dzBar','cvBase','cvPaint','cvUi','quadAlert','busy','busyLabel','busyBar','busyBarFill','busyTime','renderDot','viewBadge',
 'filmstrip','timeline','timelineTrack','btnSourcePick','srcInfo','maskControls','promptControls','shieldHint','cornerInfo','engineSel',
 'rngBrush','valBrush','rngDilate','valDilate','rngMaskOp','valMaskOp','btnRunMask',
 'promptText','stepMinus','stepPlus','stepsVal','rngDenoise','valDenoise','seedInput','btnSeed',
 'btnRunPrompt','comfyHint','cleanHistory','btnCleanUndo','btnCleanRedo',
 'replDrop','replThumb','replEmpty','btnReplPick','btnQuadReset','btnQuadOrder',
 'gateHint','replGate','rngColor','valColor','rngLight','valLight','rngGrain','valGrain','rngBlur','valBlur',
 'rngFeather','valFeather','rngOpacity','valOpacity','statsSel','btnParamUndo','btnParamRedo','btnParamsReset',
 'presetSel','presetName','btnPresetSave','btnPresetApply','btnPresetDel',
 'compareCtl','compareBaseSel','fmtSel','btnExport2','btnCleanDl','tempNote',
 'btnJobCancel','onboard','btnOnboardClose','hints',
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
const compareBaseImg = () => (S.compareBase === 'cleaned' && IMG.cleaned ? IMG.cleaned : IMG.source);
function drawBase() {
  ctxB.clearRect(0, 0, V.vw, V.vh);
  const img = IMG[S.view];
  if (!img) { requestUi(); return; }
  const w = V.iw * V.k, h = V.ih * V.k;
  ctxB.drawImage(img, V.ox, V.oy, w, h);
  const before = compareBaseImg();
  if (S.compare && S.view === 'result' && before) {
    // Левая часть — выбранная база сравнения (исходник или очищенное).
    const dx = V.ox + S.comparePos * w;
    ctxB.save(); ctxB.beginPath(); ctxB.rect(0, 0, dx, V.vh); ctxB.clip();
    ctxB.drawImage(before, V.ox, V.oy, w, h); ctxB.restore();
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
function quadArea2(q) {
  let a = 0;
  for (let i = 0; i < 4; i++) {
    const [x1, y1] = q[i], [x2, y2] = q[(i + 1) % 4];
    a += x1 * y2 - x2 * y1;
  }
  return a;
}
function quadFinite(q) {
  return Array.isArray(q) && q.length === 4 &&
    q.every(p => Array.isArray(p) && p.length === 2 && Number.isFinite(+p[0]) && Number.isFinite(+p[1]));
}
function quadValid(q) {
  return quadFinite(q) && quadConvex(q) && Math.abs(quadArea2(q)) > 1e-6;
}
function orderQuad(q) {
  if (!quadFinite(q)) return null;
  const pts = q.map(p => [+p[0], +p[1]]);
  const cx = pts.reduce((s, p) => s + p[0], 0) / 4;
  const cy = pts.reduce((s, p) => s + p[1], 0) / 4;
  const ordered = pts
    .map((p, i) => ({ p, ang: Math.atan2(p[1] - cy, p[0] - cx), i }))
    .sort((a, b) => a.ang - b.ang || a.i - b.i)
    .map(x => x.p);
  let start = 0;
  for (let i = 1; i < 4; i++)
    if (ordered[i][0] + ordered[i][1] < ordered[start][0] + ordered[start][1]) start = i;
  let rot = ordered.slice(start).concat(ordered.slice(0, start));
  if (quadArea2(rot) < 0) rot = [rot[0], rot[3], rot[2], rot[1]];
  return rot;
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
      ctxU.strokeStyle = S.quadError ? '#FF5252' : '#FFB020'; ctxU.lineWidth = 1.6;
      ctxU.setLineDash([7, 6]); ctxU.lineDashOffset = (reduced || S.mode !== 'shield') ? 0 : -(t / 45) % 13;
      ctxU.shadowColor = S.quadError ? 'rgba(255,82,82,.6)' : 'rgba(255,176,32,.6)'; ctxU.shadowBlur = 7;
      ctxU.beginPath(); ctxU.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < 4; i++) ctxU.lineTo(pts[i][0], pts[i][1]);
      ctxU.closePath(); ctxU.stroke(); ctxU.restore();
    }
    if (S.mode === 'shield') {
      pts.forEach(([x, y], i) => {
        const bad = !!(S.quadError && S.quadError.corner === i);
        const active = S.activeCorner === i;
        const hover = S.hoverCorner === i;
        const r = bad || hover ? 9.5 : active ? 8.5 : 7;
        const color = bad ? '#FF5252' : hover ? '#FF3D8A' : active ? '#22D3EE' : '#FFB020';
        ctxU.save();
        ctxU.shadowColor = bad ? 'rgba(255,82,82,.85)' : active ? 'rgba(34,211,238,.75)' : 'rgba(255,176,32,.8)';
        ctxU.shadowBlur = bad || active ? 12 : 10;
        ctxU.fillStyle = '#0B0E14'; ctxU.strokeStyle = color;
        ctxU.lineWidth = active || bad ? 2.8 : 2.4;
        ctxU.beginPath(); ctxU.arc(x, y, r, 0, 7); ctxU.fill(); ctxU.stroke();
        ctxU.shadowBlur = 0; ctxU.fillStyle = color;
        ctxU.font = '700 9px "JetBrains Mono", ui-monospace, monospace';
        ctxU.textAlign = 'center'; ctxU.textBaseline = 'middle';
        ctxU.fillText(String(i + 1), x, y + .5);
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
    ctxU.fillStyle = '#22D3EE'; ctxU.font = '700 11px Manrope, system-ui'; ctxU.textAlign = 'center'; ctxU.textBaseline = 'middle';
    ctxU.fillText('‹›', dx, cy);
    ctxU.shadowBlur = 0;
    ctxU.font = '600 10px "JetBrains Mono", ui-monospace, monospace';
    const leftLabel = S.compareBase === 'cleaned' && IMG.cleaned ? 'ДО · ОЧИЩЕНО' : 'ДО · ИСХОДНИК';
    ctxU.textAlign = 'right'; ctxU.fillText(leftLabel, dx - 20, V.oy + 16);
    ctxU.textAlign = 'left'; ctxU.fillText('ПОСЛЕ', dx + 20, V.oy + 16);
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
function setMode(m) {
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
function showQuadAlert(msg, corner = null) {
  S.quadError = { msg: String(msg || 'Некорректная геометрия щита'), corner };
  els.quadAlert.textContent = S.quadError.msg;
  els.quadAlert.hidden = false;
  requestUi();
}
function clearQuadAlert() {
  if (!S.quadError) return;
  S.quadError = null;
  els.quadAlert.hidden = true;
}
function renderCornerInfo() {
  const i = S.activeCorner;
  const show = S.mode === 'shield' && !!S.quad && S.view !== 'replacement' && S.view !== null &&
    Number.isInteger(i) && i >= 0 && i < 4 && !S.busy;
  els.cornerInfo.hidden = !show;
  if (!show) return;
  const q = S.quad[i];
  const name = ['TL', 'TR', 'BR', 'BL'][i];
  els.cornerInfo.textContent =
    `Угол ${i + 1} · ${name} · x ${(q[0] * 100).toFixed(1)}% · y ${(q[1] * 100).toFixed(1)}% · Tab — следующий`;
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
  els.btnCleanDl.disabled = !S.cleaned || !idle;
  els.cleanHistory.hidden = !(S.hist.total > 0);
  els.timeline.hidden = !(S.hist.total > 0);
  els.timelineTrack.querySelectorAll('.tl-step').forEach(b => { b.disabled = !idle; });
  els.btnCleanUndo.disabled = !(S.hist.canUndo && idle);
  els.btnCleanRedo.disabled = !(S.hist.canRedo && idle);
  els.btnQuadReset.disabled = !S.hasRepl || !idle;
  els.btnQuadOrder.disabled = !(S.hasRepl && S.quad && idle);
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
function setBusyProgress(percent, label, indeterminate = false) {
  const ind = indeterminate || !Number.isFinite(percent);
  const p = ind ? 0 : clamp(percent, 0, 100);
  els.busyBar.classList.toggle('indeterminate', ind);
  els.busyBarFill.style.width = (ind ? 35 : p) + '%';
  els.busyBar.setAttribute('aria-valuenow', String(Math.round(p)));
  if (label != null) els.busyLabel.textContent = label;
}
function setBusy(on, label) {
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

/* ═══ фоновые задачи: прогресс, стадии и отмена ═══ */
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
      const stage = j.stage || 'в очереди: ждёт слот';
      const pos = j.queue_position ? ` · позиция ${j.queue_position}` : '';
      setBusyProgress(null, `${stage}${pos}…`, true);
    } else if (j.stage) {
      const pg = Number(j.progress);
      const known = Number.isFinite(pg) && pg > 0;
      const pct = known ? ` · ${Math.round(pg)}%` : '';
      setBusyProgress(known ? pg : null, `${j.stage}${pct}…`, !known);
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
  S.activeCorner = 0;
  clearQuadAlert();
  renderCornerInfo();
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
    clearQuadAlert();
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

/* ═══ удаление объектов и история очистки ═══ */
const engineName = e => e === 'lama' ? 'LaMa' : e === 'comfyui' ? 'ComfyUI' : 'OpenCV';
function applyHistory(j) {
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
function renderTimeline() {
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
async function applyCleanResult(j, epoch, sid) {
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
async function resumeActiveJob(sid, epoch) {
  let jr;
  try { jr = await api(`/api/v1/s/${sid}/jobs`, null, 'GET'); }
  catch { return; }
  if (epoch !== S.epoch || sid !== S.sid) return;
  const jobs = Array.isArray(jr.jobs) ? jr.jobs : [];
  const active = jobs.find(j => j.status === 'queued' || j.status === 'running');
  if (!active) return;
  cancelCompose();
  jobCancelId = active.id;
  els.btnJobCancel.hidden = false;
  setBusy(true, active.stage || 'Восстановление фоновой задачи…');
  let applied = false;
  try {
    const result = await pollJob(active.id, epoch, sid);
    if (!result) return;
    applied = await applyCleanResult(result, epoch, sid);
    if (applied) toast('success', 'Фоновая задача завершена — результат применён');
  } catch (e) {
    if (e.name !== 'AbortError' && epoch === S.epoch) toast('error', e.message || String(e));
  } finally {
    jobCancelId = null;
    els.btnJobCancel.hidden = true;
    if (epoch === S.epoch && sid === S.sid) {
      setBusy(false);
      if (applied && S.hasRepl && S.quad) scheduleCompose();
    }
  }
}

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
  if (document.activeElement !== els.cvUi) els.cvUi.focus({ preventScroll: true });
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
      if (Math.hypot(p.x - pts[i][0], p.y - pts[i][1]) < hitR) {
        S.activeCorner = i;
        renderCornerInfo();
        drag = { type: 'corner', i, id: e.pointerId };
        return;
      }
    if (pointInPoly(p.x, p.y, pts)) { drag = { type: 'move', id: e.pointerId, last: p }; return; }
  }
  if (canPaint()) startPaint(e, p);
});
els.cvUi.addEventListener('pointermove', e => {
  const p = toImg(e);
  ptr.x = p.x; ptr.y = p.y; ptr.inside = true;
  if (!drag) {
    const oldHover = S.hoverCorner, oldInside = S.hoverInside;
    S.hoverCorner = -1; S.hoverInside = false;
    if (S.mode === 'shield' && S.quad && S.view !== 'replacement') {
      const pts = quadScreen(), hitR = coarse ? 24 : 13;
      for (let i = 0; i < 4; i++)
        if (Math.hypot(p.x - pts[i][0], p.y - pts[i][1]) < hitR) { S.hoverCorner = i; break; }
      S.hoverInside = S.hoverCorner < 0 && pointInPoly(p.x, p.y, pts);
    }
    if (oldHover !== S.hoverCorner || oldInside !== S.hoverInside) requestUi();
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
    if (quadValid(q)) {
      S.quad = q; S.activeCorner = drag.i;
      clearQuadAlert(); renderCornerInfo(); scheduleCompose(); requestUi();
    } else {
      showQuadAlert('Угол выходит за выпуклую форму щита — верните его внутрь', drag.i);
    }
  } else if (drag.type === 'move') {
    const dx = p.nx - drag.last.nx, dy = p.ny - drag.last.ny;
    S.quad = S.quad.map(q => [clamp(q[0] + dx, -.6, 1.6), clamp(q[1] + dy, -.6, 1.6)]);
    drag.last = p; clearQuadAlert(); renderCornerInfo(); scheduleCompose();
  } else if (drag.type === 'divider') {
    S.comparePos = clamp(p.nx, .02, .98); drawBase();
  }
});
function endDrag(e) {
  if (!drag || (e && e.pointerId !== drag.id)) return;
  const was = drag.type; drag = null;
  if (was === 'paint') updateGates();
  if (was === 'corner' || was === 'move') { renderCornerInfo(); scheduleCompose(); }
  if (was === 'paint' && S.tool === 'occluder') scheduleCompose();
  updateCursor(); requestUi();
}
els.cvUi.addEventListener('pointerup', endDrag);
els.cvUi.addEventListener('pointercancel', endDrag);
els.cvUi.addEventListener('pointerleave', () => {
  ptr.inside = false;
  if (!drag) { S.hoverCorner = -1; S.hoverInside = false; updateCursor(); requestUi(); }
});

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

/* ═══ параметры композита: история, пресеты, источник статистики ═══ */
let syncingParams = false;
let paramCoalesce = { key: '', t: 0 };
function paintParamInputs() {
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
function undoParams() {
  if (S.busy || !S.paramUndo.length) return;
  S.paramRedo.push(cloneParams(S.params));
  if (S.paramRedo.length > 60) S.paramRedo.shift();
  S.params = cloneParams(S.paramUndo.pop());
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs(); scheduleCompose(); updateGates();
  toast('info', 'Параметры отменены');
}
function redoParams() {
  if (S.busy || !S.paramRedo.length) return;
  S.paramUndo.push(cloneParams(S.params));
  if (S.paramUndo.length > 60) S.paramUndo.shift();
  S.params = cloneParams(S.paramRedo.pop());
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs(); scheduleCompose(); updateGates();
  toast('info', 'Параметры возвращены');
}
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
function renderPresets(selected) {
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
els.btnRunMask.addEventListener('click', runMask);
els.btnRunPrompt.addEventListener('click', runPrompt);
els.btnCleanUndo.addEventListener('click', () => cleanStep('undo'));
els.btnCleanRedo.addEventListener('click', () => cleanStep('redo'));
els.promptText.addEventListener('input', updateGates);
els.stepMinus.addEventListener('click', () => { S.steps = clamp(S.steps - 2, 4, 60); els.stepsVal.textContent = S.steps; });
els.stepPlus.addEventListener('click', () => { S.steps = clamp(S.steps + 2, 4, 60); els.stepsVal.textContent = S.steps; });
const rollSeed = () => els.seedInput.value = Math.floor(Math.random() * 4294967295);
els.btnSeed.addEventListener('click', rollSeed);
els.btnQuadReset.addEventListener('click', () => {
  if (!S.hasRepl || S.busy) return;
  initQuad();
  scheduleCompose();
  toast('info', 'Углы сброшены по центру');
});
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

/* ═══ онбординг и клавиатура ═══ */
const LS_ONBOARD = 'studio.onboard';
function showOnboard(focusIt) {
  els.onboard.hidden = false;
  els.btnHelp.setAttribute('aria-expanded', 'true');
  if (focusIt) {
    els.onboard.scrollIntoView({ block: 'nearest', behavior: reduced ? 'auto' : 'smooth' });
    els.btnOnboardClose.focus({ preventScroll: true });
  }
}
function hideOnboard(persist = true) {
  els.onboard.hidden = true;
  els.btnHelp.setAttribute('aria-expanded', 'false');
  if (persist) { try { localStorage.setItem(LS_ONBOARD, '1'); } catch { /* нет хранилища */ } }
}
els.btnHelp.setAttribute('aria-expanded', 'false');
els.btnHelp.addEventListener('click', () => {
  if (els.onboard.hidden) showOnboard(true);
  else { hideOnboard(); els.btnHelp.focus(); }
});
els.btnOnboardClose.addEventListener('click', () => { hideOnboard(); els.btnHelp.focus(); });

function canEditQuad() {
  return !S.busy && !!S.quad && S.hasRepl && S.view !== 'replacement' && !!S.sid;
}
function setActiveCorner(i) {
  if (!S.quad || !S.hasRepl || S.busy || S.view === 'replacement') return;
  S.activeCorner = ((i % 4) + 4) % 4;
  if (S.mode !== 'shield') setMode('shield');
  else { renderCornerInfo(); requestUi(); }
}
function moveActiveCorner(dx, dy, big) {
  if (!canEditQuad() || S.mode !== 'shield' || !Number.isInteger(S.activeCorner)) return false;
  const step = big ? 10 : 1;
  const sx = Math.max(1e-6, (V.k || 1) * Math.max(1, S.srcW));
  const sy = Math.max(1e-6, (V.k || 1) * Math.max(1, S.srcH));
  const i = S.activeCorner;
  const q = S.quad.map(p => p.slice());
  q[i] = [clamp(q[i][0] + dx * step / sx, -.6, 1.6), clamp(q[i][1] + dy * step / sy, -.6, 1.6)];
  if (!quadValid(q)) {
    showQuadAlert('Угол сделает щит невыпуклым или вырожденным — сдвиг отклонён', i);
    return false;
  }
  S.quad = q;
  clearQuadAlert();
  renderCornerInfo();
  scheduleCompose();
  requestUi();
  return true;
}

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
  if (e.defaultPrevented) return;
  const mod = e.ctrlKey || e.metaKey;
  const key = e.key.toLowerCase();
  // Параметры композита: Ctrl+Alt+Z / Ctrl+Alt+Shift+Z (в т.ч. при фокусе на слайдере).
  if (mod && e.altKey && key === 'z') {
    e.preventDefault();
    if (e.shiftKey) redoParams(); else undoParams();
    return;
  }
  if (mod && e.altKey && key === 'y') { e.preventDefault(); redoParams(); return; }
  const editingText = e.target instanceof Element && !!e.target.closest('input,textarea,select,[contenteditable]');
  if (editingText) return;
  // Tab по холсту перебирает углы 1→4, затем выпускает фокус дальше.
  if (e.key === 'Tab' && document.activeElement === els.cvUi && canEditQuad() && S.mode === 'shield' && !mod && !e.altKey) {
    const next = S.activeCorner + (e.shiftKey ? -1 : 1);
    if (next >= 0 && next < 4) {
      e.preventDefault();
      setActiveCorner(next);
      return;
    }
  }
  if (mod && key === 'z') {
    e.preventDefault();
    if (e.shiftKey) redoStroke(); else undoStroke();
    return;
  }
  if (mod && key === 'y') { e.preventDefault(); redoStroke(); return; }
  if (!mod && !e.altKey && /^[1-4]$/.test(e.key)) {
    if (S.quad && S.hasRepl && S.view !== 'replacement' && S.sid) {
      e.preventDefault();
      setActiveCorner(+e.key - 1);
    }
    return;
  }
  if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) {
    if (S.mode === 'shield' && canEditQuad()) {
      e.preventDefault();
      const dx = e.key === 'ArrowLeft' ? -1 : e.key === 'ArrowRight' ? 1 : 0;
      const dy = e.key === 'ArrowUp' ? -1 : e.key === 'ArrowDown' ? 1 : 0;
      moveActiveCorner(dx, dy, e.shiftKey);
    }
    return;
  }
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
  S.hist = { index: 0, total: 0, canUndo: false, canRedo: false, entries: [] };
  S.compare = false; S.compareBase = 'source'; S.hoverCorner = -1; S.hoverInside = false;
  S.activeCorner = 0; S.quadError = null;
  els.quadAlert.hidden = true;
  S.params = cloneParams();
  S.paramUndo = []; S.paramRedo = [];
  S.presets = {};
  paramCoalesce = { key: '', t: 0 };
  paintParamInputs();
  renderPresets('');
  renderTimeline();
  renderCornerInfo();
  for (const k of Object.keys(IMG)) delete IMG[k];
  ['source', 'cleaned', 'replacement', 'result'].forEach(v => setSlot(v, null));
  els.replThumb.hidden = true; els.replThumb.removeAttribute('src');
  els.replEmpty.style.display = '';
  els.chipSession.hidden = true; els.srcInfo.textContent = '—';
  els.tempNote.textContent = 'Сессии сохраняются в temp/<дата-время>';
  els.btnCompare.classList.remove('active');
  if (full) {
    rememberSession(null);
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
  if (st.quad && quadValid(st.quad)) S.quad = st.quad.map(p => [+p[0], +p[1]]);
  S.params = cloneParams(st.params || {});
  paintParamInputs();
  S.presets = st.presets && typeof st.presets === 'object' ? st.presets : {};
  renderPresets('');
  if (st.history) applyHistory(st.history);
  if (S.hasRepl) { if (!S.quad) initQuad(); setMode('shield'); }
  else setMode('mask');
  sizeCanvases();
  setView(files['cleaned.png'] ? 'cleaned' : 'source');
  toast('info', 'Сессия восстановлена: ' + sid);
  if (S.hasRepl && S.quad) scheduleCompose();
  resumeActiveJob(sid, S.epoch);
});

/* ═══ старт ═══ */
new ResizeObserver(() => sizeCanvases()).observe(els.viewport);
window.addEventListener('resize', sizeCanvases);
rollSeed();
sizeCanvases();
setMode('mask');
updateGates();
try { if (!localStorage.getItem(LS_ONBOARD)) showOnboard(false); } catch { showOnboard(false); }
applyCaps(false).catch(() => toast('warn', 'Сервер не отвечает — обновите страницу'));
restoreSession();
})();
