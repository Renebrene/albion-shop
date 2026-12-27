/**
 * Холсты редактора: вписывание изображения, маска/защита/окклюдер, UI-слой
 * (углы щита, направляющие, разделитель «до/после», курсор кисти).
 * Рисование UI идёт по требованию через requestAnimationFrame.
 * @module canvas
 */
import {
  S, IMG, V, els, ctxB, ctxP, ctxU, reduced,
} from './state.js';

/**
 * Подгоняет размеры всех трёх canvas под viewport (с учётом DPR)
 * и перерисовывает базовый слой, маску и UI.
 */
export function sizeCanvases() {
  const r = els.viewport.getBoundingClientRect();
  V.vw = Math.max(60, r.width); V.vh = Math.max(60, r.height);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  for (const [cv, ctx] of [[els.cvBase, ctxB], [els.cvPaint, ctxP], [els.cvUi, ctxU]]) {
    cv.width = Math.round(V.vw * dpr); cv.height = Math.round(V.vh * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  fitView(); replayStrokes(); drawBase();
  syncZoomUi();
}

function clampPan() {
  // Не даём увести изображение полностью за край (минимум 40 px видно).
  const w = V.iw * V.k, h = V.ih * V.k;
  const minX = 40 - w / 2 - V.vw / 2;
  const maxX = V.vw / 2 + w / 2 - 40;
  const minY = 40 - h / 2 - V.vh / 2;
  const maxY = V.vh / 2 + h / 2 - 40;
  V.panX = Math.max(minX, Math.min(maxX, V.panX));
  V.panY = Math.max(minY, Math.min(maxY, V.panY));
}

function applyView() {
  V.k = Math.max(0.01, V.fitK * V.zoom);
  clampPan();
  V.ox = (V.vw - V.iw * V.k) / 2 + V.panX;
  V.oy = (V.vh - V.ih * V.k) / 2 + V.panY;
  const img = IMG[S.view];
  els.stageMeta.textContent = img ? `${V.iw}×${V.ih} · ${Math.round(V.k * 100)}%` : (S.sid ? `${S.srcW}×${S.srcH}` : '—');
  drawBase();
  syncZoomUi();
}

/** Вписывает текущее изображение в холст с полями 14 px и обновляет метаданные. */
export function fitView() {
  const img = IMG[S.view];
  if (!img) {
    V.iw = 0; V.ih = 0; V.fitK = 1; V.k = 1; V.ox = 0; V.oy = 0; V.panX = 0; V.panY = 0;
    els.stageMeta.textContent = S.sid ? `${S.srcW}×${S.srcH}` : '—';
    syncZoomUi();
    return;
  }
  V.iw = img.naturalWidth; V.ih = img.naturalHeight;
  V.fitK = Math.min((V.vw - 28) / V.iw, (V.vh - 28) / V.ih);
  if (V.zoomMode === 'fit') { V.zoom = 1; V.panX = 0; V.panY = 0; }
  V.k = V.fitK * V.zoom;
  clampPan();
  V.ox = (V.vw - V.iw * V.k) / 2 + V.panX;
  V.oy = (V.vh - V.ih * V.k) / 2 + V.panY;
  els.stageMeta.textContent = `${V.iw}×${V.ih} · ${Math.round(V.k * 100)}%`;
  syncZoomUi();
}

/** Сбрасывает зум/пан в режим «вписать» (без перерисовки). */
export function resetZoom() { V.zoomMode = 'fit'; V.zoom = 1; V.panX = 0; V.panY = 0; }

/** Сброс масштаба к режиму «вписать». */
export function zoomFit() {
  resetZoom();
  fitView(); drawBase(); syncZoomUi();
}

/** Реальный размер 1:1 (100% от пикселей изображения). */
export function zoomActual() {
  if (!IMG[S.view]) return;
  V.zoomMode = 'free';
  V.zoom = 1 / Math.max(V.fitK, 1e-6);
  V.panX = 0; V.panY = 0;
  V.k = 1;
  V.ox = (V.vw - V.iw) / 2;
  V.oy = (V.vh - V.ih) / 2;
  els.stageMeta.textContent = `${V.iw}×${V.ih} · 100%`;
  drawBase(); syncZoomUi();
}

/**
 * Зум относительно точки экрана (CSS px внутри viewport).
 * @param {number} factor множитель (>1 приблизить)
 * @param {number} cx координата X в viewport
 * @param {number} cy координата Y в viewport
 */
export function zoomAt(factor, cx, cy) {
  if (!IMG[S.view]) return;
  const oldK = V.k;
  const newZoom = Math.max(0.05, Math.min(40, V.zoom * factor));
  const newK = V.fitK * newZoom;
  if (Math.abs(newK - oldK) < 1e-6) return;
  const ix = (cx - V.ox) / oldK;
  const iy = (cy - V.oy) / oldK;
  V.zoom = newZoom;
  V.zoomMode = 'free';
  V.k = newK;
  V.ox = cx - ix * V.k;
  V.oy = cy - iy * V.k;
  V.panX = V.ox - (V.vw - V.iw * V.k) / 2;
  V.panY = V.oy - (V.vh - V.ih * V.k) / 2;
  clampPan();
  V.ox = (V.vw - V.iw * V.k) / 2 + V.panX;
  V.oy = (V.vh - V.ih * V.k) / 2 + V.panY;
  els.stageMeta.textContent = `${V.iw}×${V.ih} · ${Math.round(V.k * 100)}%`;
  drawBase(); syncZoomUi();
}

/** Увеличить к центру. */
export function zoomIn() { zoomAt(1.25, V.vw / 2, V.vh / 2); }
/** Уменьшить от центра. */
export function zoomOut() { zoomAt(1 / 1.25, V.vw / 2, V.vh / 2); }

/** Панорамирование на дельту в CSS px. */
export function panBy(dx, dy) {
  if (!IMG[S.view]) return;
  V.zoomMode = 'free';
  V.panX += dx;
  V.panY += dy;
  applyView();
}

/** Синхронизирует подпись и активные кнопки масштаба. */
export function syncZoomUi() {
  if (!els.zoomLabel) return;
  const img = IMG[S.view];
  if (!img) {
    els.zoomLabel.textContent = '—';
    els.btnZoomFit?.classList.remove('active');
    els.btnZoom100?.classList.remove('active');
    return;
  }
  const pct = Math.round(V.k * 100);
  els.zoomLabel.textContent = V.zoomMode === 'fit' ? `Вписать ${pct}%` : `${pct}%`;
  els.btnZoomFit?.classList.toggle('active', V.zoomMode === 'fit');
  const is100 = Math.abs(V.k - 1) < 0.01;
  els.btnZoom100?.classList.toggle('active', is100 && V.zoomMode !== 'fit');
}

/** Изображение-база для левой части сравнения «до/после». */
export const compareBaseImg = () => (S.compareBase === 'cleaned' && IMG.cleaned ? IMG.cleaned : IMG.source);

/** Рисует текущий вид (и левую часть сравнения «до/после», если включено). */
export function drawBase() {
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

/** Можно ли рисовать кистью в текущем виде. */
export const paintable = () => S.view === 'source' || S.view === 'cleaned';

/** Можно ли сейчас редактировать маску/защиту/окклюдер. */
export const canPaint = () =>
  paintable() || (S.mode === 'shield' && S.view === 'result' && S.tool === 'occluder');

/**
 * Возвращает список штрихов по типу слоя.
 * @param {'mask'|'protect'|'occluder'} kind слой
 * @returns {object[]} массив штрихов
 */
export const strokeList = kind =>
  kind === 'protect' ? S.protectStrokes : kind === 'occluder' ? S.occluderStrokes : S.strokes;

/** Показывает/скрывает слой маски в зависимости от вида и инструмента. */
export function refreshPaintVis() {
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

/** Перерисовывает слой маски, защиты и окклюдера по спискам штрихов. */
export function replayStrokes() {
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

/** PNG data URL маски удаления. */
export function maskDataURL() { return strokesDataURL(S.strokes); }
/** PNG data URL защитной маски. */
export function protectDataURL() { return strokesDataURL(S.protectStrokes); }
/** PNG data URL маски окклюдера (провода/ветки поверх щита). */
export function occluderDataURL() { return strokesDataURL(S.occluderStrokes); }

/* ═══ UI-слой: курсор, углы, разделитель — rAF только при изменениях ═══ */
/** Позиция указателя над холстом в CSS-пикселях. */
export const ptr = { x: 0, y: 0, inside: false };
let uiRaf = 0;

/** Планирует перерисовку UI-слоя, если она ещё не запланирована. */
export function requestUi() {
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

/** Экранные координаты четырёх углов quad в текущем масштабе. */
export const quadScreen = () =>
  S.quad.map(q => [V.ox + q[0] * V.iw * V.k, V.oy + q[1] * V.ih * V.k]);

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
  if (ptr.inside && !S.busy && !S.spaceHeld && canPaint()) {
    const r = Math.max(2, S.brushSize * V.k / 2);
    const color = S.tool === 'eraser' ? '#22D3EE' : (S.tool === 'protect' ? '#38BDF8' : (S.tool === 'occluder' ? '#34D399' : '#FF3D8A'));
    ctxU.save();
    ctxU.strokeStyle = color;
    ctxU.lineWidth = 1.5; ctxU.setLineDash(S.tool === 'eraser' ? [4, 4] : []);
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, r, 0, 7); ctxU.stroke();
    ctxU.shadowColor = 'rgba(0,0,0,.8)'; ctxU.shadowBlur = 2;
    ctxU.strokeStyle = 'rgba(0,0,0,.45)'; ctxU.lineWidth = 2.5; ctxU.setLineDash(S.tool === 'eraser' ? [4, 4] : []);
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, r, 0, 7); ctxU.stroke();
    ctxU.shadowBlur = 0;
    ctxU.strokeStyle = color; ctxU.lineWidth = 1.5;
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, r, 0, 7); ctxU.stroke();
    // центральная точка
    ctxU.setLineDash([]);
    ctxU.fillStyle = color;
    ctxU.beginPath(); ctxU.arc(ptr.x, ptr.y, 1.8, 0, 7); ctxU.fill();
    // перекрестие для точности
    const cr = Math.min(r, 8);
    if (r > 6) {
      ctxU.strokeStyle = color; ctxU.lineWidth = 1;
      ctxU.beginPath();
      ctxU.moveTo(ptr.x - cr, ptr.y); ctxU.lineTo(ptr.x - 3, ptr.y);
      ctxU.moveTo(ptr.x + 3, ptr.y); ctxU.lineTo(ptr.x + cr, ptr.y);
      ctxU.moveTo(ptr.x, ptr.y - cr); ctxU.lineTo(ptr.x, ptr.y - 3);
      ctxU.moveTo(ptr.x, ptr.y + 3); ctxU.lineTo(ptr.x, ptr.y + cr);
      ctxU.stroke();
    }
    ctxU.restore();
  }
}
requestUi();

/** Подбирает CSS-курсор холста под текущий режим и наведение на угол/щит. */
export function updateCursor() {
  let c = 'default';
  if (S.spaceHeld) c = 'grab';
  else if (S.busy) c = 'wait';
  else if (S.mode === 'shield' && S.tool === 'occluder' && S.view === 'result') c = 'none';
  else if (S.mode === 'shield' && S.quad && S.view !== 'replacement')
    c = S.hoverCorner >= 0 ? 'grab' : (S.hoverInside ? 'move' : 'default');
  else if (canPaint()) c = 'none';
  else if (S.compare && S.view === 'result') c = 'ew-resize';
  els.cvUi.style.cursor = c;
}

/** Кратковременная подсветка viewport после обновления предпросмотра. */
export function flash() {
  els.viewport.classList.remove('flash'); void els.viewport.offsetWidth;
  els.viewport.classList.add('flash');
}
