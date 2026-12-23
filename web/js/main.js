/**
 * Точка входа ESM-версии редактора «Фотомонтаж»: инициализация модулей,
 * размер холстов, capabilities сервера и восстановление последней сессии.
 * @module main
 */
import { els } from './state.js';
import { toast } from './api.js';
import { sizeCanvases } from './canvas.js';
import { setMode, updateGates, rollSeed } from './ui.js';
import { initCompose } from './compose.js';
import { initJobs } from './jobs.js';
import { initHistory } from './history.js';
import { initInput } from './input.js';
import { initSession, applyCaps, restoreSession } from './session.js';
import { initConfirm } from './api.js';
import { initOnboard } from './onboard.js';

initConfirm();
initOnboard();
initCompose();
initJobs();
initHistory();
initInput();
initSession();

new ResizeObserver(() => sizeCanvases()).observe(els.viewport);
window.addEventListener('resize', sizeCanvases);
rollSeed();
sizeCanvases();
setMode('mask');
updateGates();
applyCaps(false).catch(() => toast('warn', 'Сервер не отвечает — обновите страницу'));
restoreSession();
