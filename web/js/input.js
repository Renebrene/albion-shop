/**
 * Ввод пользователя: кисть/углы/разделитель указателем, горячие клавиши
 * (включая управление активным углом с клавиатуры), инструменты и слайдеры
 * кисти/маски.
 * @module input
 */
import { S, IMG, V, els, clamp, coarse } from './state.js';
import { hideConfirm, confirmAccept } from './api.js';
import {
  canPaint, strokeList, replayStrokes, updateCursor, requestUi, drawBase, quadScreen, ptr,
} from './canvas.js';
import {
  updateGates, setMode, setTool, renderCornerInfo, showQuadAlert, clearQuadAlert, paintTrack,
} from './ui.js';
import { scheduleCompose, undoParams, redoParams } from './compose.js';
import { quadValid, pointInPoly } from './geometry.js';

/* ═══ указатель: маска / углы / разделитель ═══ */
let drag = null;
const toImg = e => {
  const r = els.cvUi.getBoundingClientRect();
  const x = e.clientX - r.left, y = e.clientY - r.top;
  return { x, y, ix: (x - V.ox) / V.k, iy: (y - V.oy) / V.k,
           nx: (x - V.ox) / (V.iw * V.k), ny: (y - V.oy) / (V.ih * V.k) };
};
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
function endDrag(e) {
  if (!drag || (e && e.pointerId !== drag.id)) return;
  const was = drag.type; drag = null;
  if (was === 'paint') updateGates();
  if (was === 'corner' || was === 'move') { renderCornerInfo(); scheduleCompose(); }
  if (was === 'paint' && S.tool === 'occluder') scheduleCompose();
  updateCursor(); requestUi();
}

/* ═══ углы с клавиатуры ═══ */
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

/* ═══ штрихи и слайдеры ═══ */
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
function bindRange(input, out, fmt, onChange) {
  const h = () => { paintTrack(input); if (out) out.textContent = fmt(+input.value); onChange(+input.value); };
  input.addEventListener('input', h); paintTrack(input); if (out) out.textContent = fmt(+input.value);
}

function onKeyDown(e) {
  if (!els.confirmBox.hidden) {
    if (e.key === 'Escape') { e.preventDefault(); hideConfirm(); return; }
    if (e.key === 'Tab') {
      const f = [els.confirmCancel, els.confirmOk];
      const i = f.indexOf(document.activeElement);
      e.preventDefault();
      f[(i + (e.shiftKey ? -1 : 1) + f.length) % f.length].focus();
      return;
    }
    if (e.key === 'Enter' && confirmAccept()) { e.preventDefault(); }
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
}

/** Подключает инструменты, слайдеры, указатель и горячие клавиши. */
export function initInput() {
  bindRange(els.rngBrush, els.valBrush, v => v + ' px', v => S.brushSize = v);
  bindRange(els.rngDilate, els.valDilate, v => v + ' px', v => S.dilate = v);
  bindRange(els.rngMaskOp, els.valMaskOp, v => v + '%', v => { S.maskOpacity = v / 100; replayStrokes(); });
  bindRange(els.rngDenoise, els.valDenoise, v => v + '%', () => {});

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

  els.cvUi.addEventListener('contextmenu', e => e.preventDefault());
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
  els.cvUi.addEventListener('pointerup', endDrag);
  els.cvUi.addEventListener('pointercancel', endDrag);
  els.cvUi.addEventListener('pointerleave', () => {
    ptr.inside = false;
    if (!drag) { S.hoverCorner = -1; S.hoverInside = false; updateCursor(); requestUi(); }
  });

  window.addEventListener('keydown', onKeyDown);
}
