/**
 * Жизненный цикл сессии: загрузка исходника и замены, новая сессия, сброс
 * состояния, восстановление последней сессии, возможности сервера и drag&drop.
 * @module session
 */
import {
  S, IMG, els, CAPS, LS_SID, rememberSession, loadImg, cloneParams,
} from './state.js';
import {
  api, abortInflight, xhrUpload, wrap, toast, showConfirm,
} from './api.js';
import { sizeCanvases, replayStrokes, resetZoom } from './canvas.js';
import {
  setView, setMode, setTool, setSlot, updateGates, setBusy, renderCornerInfo, clearQuadAlert, rollSeed,
} from './ui.js';
import {
  initQuad, scheduleCompose, cancelCompose, paintParamInputs, renderPresets, resetComposeState,
} from './compose.js';
import { applyHistory, renderTimeline, applyCleanResult } from './history.js';
import { resumeActiveJob, cancelActiveJob } from './jobs.js';
import { quadValid } from './geometry.js';

/**
 * Полностью сбрасывает клиентское состояние (при новой сессии или загрузке фото).
 * @param {boolean} full true — также очистить localStorage, промт, шаги и seed
 */
function resetState(full) {
  cancelActiveJob();
  els.btnJobCancel.hidden = true;
  S.epoch++;
  abortInflight();
  cancelCompose();
  setBusy(false);
  S.sid = S.dir = null; S.srcW = S.srcH = S.replW = S.replH = 0;
  S.strokes = []; S.protectStrokes = []; S.occluderStrokes = []; S.redoStrokes = []; S.quad = null;
  S.cleaned = S.hasRepl = S.hasResult = false;
  S.hist = { index: 0, total: 0, canUndo: false, canRedo: false, entries: [] };
  S.compare = false; S.compareBase = 'source'; S.hoverCorner = -1; S.hoverInside = false;
  S.activeCorner = 0; S.quadError = null;
  S.quadAuto = false; S.detectBusy = false; S.quadCands = []; S.quadCandIdx = -1;
  els.quadAlert.hidden = true;
  resetComposeState();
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
  resetZoom();
  setView(null); replayStrokes(); updateGates();
}

/* ═══ загрузка файлов ═══ */
const FILE_MIME = /^image\/(jpeg|png|webp|mpo)$/i;
const FILE_EXT = /\.(jpe?g|png|webp|mpo)$/i;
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
  resetZoom();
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
  if (S.quadAuto && S.quad && quadValid(S.quad)) {
    S.activeCorner = 0; clearQuadAlert(); renderCornerInfo();
  } else initQuad();
  setMode('shield');
  els.topProgress.style.width = '0';
  toast('success', S.quadAuto
    ? 'Фото замены загружено — щит найден автоматически, поправьте углы при необходимости'
    : 'Фото замены загружено — тяните углы на щит');
  updateGates(); scheduleCompose();
});

/* ═══ возможности сервера ═══ */
/**
 * Запрашивает у сервера доступные движки (LaMa/CUDA/ComfyUI) и обновляет чипы.
 * @param {boolean} [force] true — перепроверить готовность на сервере
 */
export const applyCaps = wrap(async (force) => {
  const j = await api('/api/v1/caps' + (force ? '?force=1' : ''), null, 'GET');
  Object.assign(CAPS, j);
  els.chipLama.className = 'chip ' + (j.lama ? 'ok' : 'off');
  els.chipLama.title = j.lama ? 'LaMa готова' : (j.lama_installed ? 'Веса LaMa не загружены — scripts/download_models.py' : 'LaMa не установлена (requirements-gpu.txt)');
  els.chipCuda.className = 'chip ' + (j.cuda ? 'ok' : 'off');
  els.chipComfy.className = 'chip ' + (j.comfyui ? 'ok' : 'off');
  els.chipComfy.title = j.comfyui ? ('ComfyUI: ' + (j.comfyui_model || 'модель не найдена')) : ('Недоступен: ' + j.comfyui_url);
  els.engineSel.querySelector('option[value="lama"]').disabled = !j.lama;
  if (!j.lama && els.engineSel.value === 'lama') els.engineSel.value = 'opencv';
  const det = j.shield || {};
  els.btnQuadAuto.title = det.active === 'ml-onnx'
    ? 'Автопоиск щита: YOLO-World ONNX (bbox + уточнение сторон); найденный quad можно подвинуть вручную'
    : (det.engine === 'ml'
      ? 'Автопоиск недоступен: ONNX-модель детектора не найдена'
      : 'Автопоиск щита: контурный детектор (ONNX-модель не найдена); найденный quad можно подвинуть вручную');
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

/* ═══ восстановление последней сессии ═══ */
/** Восстанавливает последнюю сессию из localStorage (слота, параметры, история, задача). */
export const restoreSession = wrap(async () => {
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
  resetZoom();
  sizeCanvases();
  setView(files['cleaned.png'] ? 'cleaned' : 'source');
  toast('info', 'Сессия восстановлена: ' + sid);
  const epoch = S.epoch;
  if (S.hasRepl && S.quad) scheduleCompose();
  resumeActiveJob(sid, epoch, j => applyCleanResult(j, epoch, sid));
});

/** Подключает кнопки загрузки файлов, drag&drop, буфер обмена, новую сессию и чипы. */
export function initSession() {
  els.btnNew.addEventListener('click', () => {
    if (!S.sid) { toast('info', 'Сессия ещё не начата — просто загрузите фото'); return; }
    showConfirm('Начать новую сессию?',
      `Файлы текущей сессии останутся на диске: temp/${S.dir}`, 'Создать', () => {
        resetState(true); toast('success', 'Новая сессия — загрузите фото щита');
      });
  });

  els.dzPick.addEventListener('click', () => els.fileSource.click());
  els.btnSourcePick.addEventListener('click', () => els.fileSource.click());
  els.btnReplPick.addEventListener('click', () => els.fileRepl.click());
  els.replDrop.addEventListener('click', () => els.fileRepl.click());
  els.replDrop.addEventListener('keydown', e => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); els.fileRepl.click(); }
  });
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

  [els.chipLama, els.chipCuda, els.chipComfy].forEach(c => c.addEventListener('click', () => applyCaps(true)));
}
