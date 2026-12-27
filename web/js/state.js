/**
 * Общее состояние редактора «Фотомонтаж»: ссылки на DOM, дефолты и утилиты.
 * Модуль не импортирует другие модули приложения — только браузерные API.
 * @module state
 */

/** Значения параметров композита по умолчанию (только яркость, stats=shield). */
export const PARAM_DEFAULTS = Object.freeze({
  color: 0, light: 55, grain: 30, blur: .6, feather: 6, opacity: 100, stats: 'shield',
});

/** Спецификация слайдеров параметров: [id range, id output, ключ params, формат]. */
export const PARAM_SPECS = [
  ['rngColor', 'valColor', 'color', v => v + '%'],
  ['rngLight', 'valLight', 'light', v => v + '%'],
  ['rngGrain', 'valGrain', 'grain', v => v + '%'],
  ['rngBlur', 'valBlur', 'blur', v => v.toFixed(1) + ' px'],
  ['rngFeather', 'valFeather', 'feather', v => v + ' px'],
  ['rngOpacity', 'valOpacity', 'opacity', v => v + '%'],
];

/**
 * Копирует параметры композита поверх значений по умолчанию.
 * @param {Partial<typeof PARAM_DEFAULTS>} [p] исходные параметры
 * @returns {typeof PARAM_DEFAULTS} полный объект параметров
 */
export const cloneParams = p => ({ ...PARAM_DEFAULTS, ...(p || {}) });

/** @typedef {'source'|'cleaned'|'replacement'|'result'} ViewName */
/** @typedef {[number, number]} Point2 */

/** Глобальное состояние клиента (одна вкладка = одна сессия). */
export const S = {
  sid: null, dir: null, srcW: 0, srcH: 0, replW: 0, replH: 0,
  mode: 'mask', tool: 'brush', brushSize: 48, maskOpacity: .5, dilate: 6,
  strokes: [], protectStrokes: [], occluderStrokes: [], redoStrokes: [], strokeSeq: 0, quad: null, view: null,
  cleaned: false, hasRepl: false, hasResult: false, exportBusy: false,
  hist: { index: 0, total: 0, canUndo: false, canRedo: false, entries: [] },
  epoch: 0,
  params: cloneParams(),
  presets: {}, paramUndo: [], paramRedo: [],
  steps: 24, busy: false, guides: true, compare: false, comparePos: .5, compareBase: 'source',
  activeCorner: 0, quadError: null,
  hoverCorner: -1, hoverInside: false,
  spaceHeld: false,
  // Автопоиск щита (4.3): найденный quad, флаг «оставить при загрузке замены»,
  // кандидаты для перебора повторным нажатием и индикатор запроса.
  quadAuto: false, detectBusy: false, quadCands: [], quadCandIdx: -1,
};

/** Возможности сервера (заполняются из GET /api/v1/caps). */
export const CAPS = { lama: false, cuda: false, comfyui: false, comfyui_model: null, shield: null };

/** Загруженные изображения по слотам: source, cleaned, replacement, result. */
export const IMG = {};

/** Геометрия вписанного в холст изображения + зум/пан пользователя. */
export const V = {
  vw: 0, vh: 0, k: 1, ox: 0, oy: 0, iw: 0, ih: 0,
  fitK: 1, zoom: 1, panX: 0, panY: 0, zoomMode: 'fit',
};

export const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
export const coarse = matchMedia('(pointer: coarse)').matches;

const $ = id => document.getElementById(id);

/** Словарь всех используемых DOM-элементов по id. */
export const els = {};
[
  'chipLama', 'chipCuda', 'chipComfy', 'chipSession', 'btnHelp', 'btnNew', 'btnExport', 'btnExportLabel', 'topProgress',
  'toolBrush', 'toolEraser', 'toolProtect', 'toolOccluder', 'btnUndo', 'btnRedo', 'btnClearMask', 'btnGuides', 'btnCompare', 'stageMeta', 'viewport',
  'dropzone', 'dzPick', 'dzBar', 'cvBase', 'cvPaint', 'cvUi', 'quadAlert', 'busy', 'busyLabel', 'busyBar', 'busyBarFill', 'busyTime', 'renderDot', 'viewBadge',
  'filmstrip', 'timeline', 'timelineTrack', 'btnSourcePick', 'srcInfo', 'maskControls', 'promptControls', 'shieldHint', 'cornerInfo', 'engineSel',
  'rngBrush', 'valBrush', 'rngDilate', 'valDilate', 'rngMaskOp', 'valMaskOp', 'btnRunMask',
  'promptText', 'stepMinus', 'stepPlus', 'stepsVal', 'rngDenoise', 'valDenoise', 'seedInput', 'btnSeed',
  'btnRunPrompt', 'comfyHint', 'cleanHistory', 'btnCleanUndo', 'btnCleanRedo',
  'replDrop', 'replThumb', 'replEmpty', 'btnReplPick', 'btnQuadReset', 'btnQuadOrder', 'btnQuadAuto',
  'gateHint', 'replGate', 'rngColor', 'valColor', 'rngLight', 'valLight', 'rngGrain', 'valGrain', 'rngBlur', 'valBlur',
  'rngFeather', 'valFeather', 'rngOpacity', 'valOpacity', 'statsSel', 'btnParamUndo', 'btnParamRedo', 'btnParamsReset',
  'presetSel', 'presetName', 'btnPresetSave', 'btnPresetApply', 'btnPresetDel',
  'compareCtl', 'compareBaseSel', 'fmtSel', 'btnExport2', 'btnCleanDl', 'tempNote',
  'btnJobCancel', 'onboard', 'btnOnboardClose', 'hints',
  'toasts', 'confirmBox', 'confirmTitle', 'confirmText', 'confirmOk', 'confirmCancel', 'fileSource', 'fileRepl',
  'zoomBar', 'btnZoomOut', 'btnZoomIn', 'btnZoomFit', 'btnZoom100', 'zoomLabel',
  'btnFrameAuto',
].forEach(id => els[id] = $(id));

export const ctxB = els.cvBase.getContext('2d');
export const ctxP = els.cvPaint.getContext('2d');
export const ctxU = els.cvUi.getContext('2d');

/** Подписи бейджа текущего вида. */
export const VIEW_LABEL = { source: 'ИСХОДНИК', cleaned: 'ОЧИЩЕНО', replacement: 'ЗАМЕНА', result: 'РЕЗУЛЬТАТ' };

/**
 * Ограничивает значение отрезком [a, b].
 * @param {number} v значение
 * @param {number} a минимум
 * @param {number} b максимум
 * @returns {number} ограниченное значение
 */
export const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

/**
 * Загружает изображение по URL и ждёт его декодирования.
 * @param {string} url адрес изображения
 * @returns {Promise<HTMLImageElement>} загруженный элемент img
 */
export const loadImg = url => new Promise((res, rej) => {
  const i = new Image();
  i.onload = () => res(i);
  i.onerror = () => rej(new Error('Не удалось загрузить изображение'));
  i.src = url;
});

export const LS_SID = 'studio.sid';

/**
 * Запоминает (или забывает) id последней сессии в localStorage.
 * @param {string|null} sid идентификатор сессии
 */
export function rememberSession(sid) {
  try {
    if (sid) localStorage.setItem(LS_SID, sid);
    else localStorage.removeItem(LS_SID);
  } catch { /* приватный режим / отключённое хранилище */ }
}
