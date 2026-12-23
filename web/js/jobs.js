/**
 * Фоновые задачи сервера: опрос статуса/прогресса/очереди, отмена и
 * восстановление активной задачи после перезагрузки страницы.
 * @module jobs
 */
import { S, els } from './state.js';
import { api, wrap, toast } from './api.js';
import { setBusy, setBusyProgress } from './ui.js';
import { cancelCompose, scheduleCompose } from './compose.js';

let jobCancelId = null;

/**
 * Опрашивает задачу до завершения, обновляя полосу прогресса и стадию.
 * Возвращает null, если за время ожидания сменилась сессия/эпоха.
 * @param {string} id идентификатор задачи
 * @param {number} epoch эпоха клиента
 * @param {string} sid идентификатор сессии
 * @returns {Promise<object|null>} результат задачи или null
 */
export async function pollJob(id, epoch, sid) {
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

/**
 * Запускает фоновую задачу через API и ждёт её завершения под оверлеем.
 * @param {string} path путь POST-запуска задачи
 * @param {object} body тело запроса
 * @param {string} label подпись оверлея
 * @returns {Promise<object|null>} результат задачи
 */
export async function runJob(path, body, label) {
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

/**
 * Отменяет активную задачу (если есть) и сбрасывает ссылку на неё.
 * Используется при смене/сбросе сессии.
 */
export function cancelActiveJob() {
  if (jobCancelId) {
    fetch(`/api/v1/jobs/${jobCancelId}/cancel`, { method: 'POST' }).catch(() => {});
    jobCancelId = null;
  }
  els.btnJobCancel.hidden = true;
}

/**
 * Находит незавершённую задачу сессии после перезагрузки и дожидается её.
 * @param {string} sid идентификатор сессии
 * @param {number} epoch эпоха клиента
 * @param {(result: object) => Promise<boolean>} applyResult применение результата
 */
export async function resumeActiveJob(sid, epoch, applyResult) {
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
    applied = await applyResult(result);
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

/** Подключает кнопку отмены активной задачи. */
export function initJobs() {
  els.btnJobCancel.addEventListener('click', wrap(async () => {
    if (!jobCancelId) return;
    els.btnJobCancel.disabled = true;
    try { await api(`/api/v1/jobs/${jobCancelId}/cancel`); }
    finally { els.btnJobCancel.disabled = false; }
  }));
}
