/**
 * E2E-сценарий редактора «Фотомонтаж» (Playwright + headless Chromium).
 *
 * Поднимает временный сервер FastAPI (OpenCV-инпейнт, без ComfyUI и GPU),
 * проходит полный путь монтажёра: загрузка → маска/защита → инпейнт →
 * замена → геометрия щита (клавиатура/ошибки/упорядочивание) → параметры,
 * undo/redo, пресеты → сравнение «до/после» → экспорт → восстановление
 * сессии после перезагрузки → новая сессия.
 *
 * Запуск:
 *   npm run e2e                 (нужен python с server/requirements-dev.txt)
 *   PYTHON=/path/to/python npm run e2e
 *   E2E_BASE_URL=http://127.0.0.1:8000 npm run e2e   (к уже запущенному серверу)
 *   E2E_CHROME=/path/to/chrome npm run e2e
 */
import { spawn } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, statSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import zlib from 'node:zlib';
import { chromium } from 'playwright-core';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const sleep = ms => new Promise(r => setTimeout(r, ms));

/* ─── мини-генератор PNG (без внешних зависимостей) ─── */
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320 ^ (c >>> 1)) : (c >>> 1);
    t[n] = c >>> 0;
  }
  return t;
})();
function crc32(buf) {
  let c = 0xFFFFFFFF;
  for (const b of buf) c = CRC_TABLE[(c ^ b) & 0xFF] ^ (c >>> 8);
  return (c ^ 0xFFFFFFFF) >>> 0;
}
function chunk(type, data) {
  const len = Buffer.alloc(4); len.writeUInt32BE(data.length, 0);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(body), 0);
  return Buffer.concat([len, body, crc]);
}
function makePng(w, h, rgbAt) {
  const raw = Buffer.alloc((w * 3 + 1) * h);
  for (let y = 0; y < h; y++) {
    const off = y * (w * 3 + 1);
    raw[off] = 0;
    for (let x = 0; x < w; x++) {
      const [r, g, b] = rgbAt(x, y);
      raw[off + 1 + x * 3] = r; raw[off + 2 + x * 3] = g; raw[off + 3 + x * 3] = b;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4);
  ihdr[8] = 8; ihdr[9] = 2; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}
/** Исходник 900×600: небо, трава, круглый щит со старой рекламой и веткой. */
function sourcePng() {
  return makePng(900, 600, (x, y) => {
    const inShield = (x - 420) ** 2 + (y - 300) ** 2 < 170 ** 2;
    if (inShield) {
      if (x > 460 && x < 640 && y > 220 && y < 330) return [200, 40, 40];
      return [235, 215, 170];
    }
    const branch = Math.abs(y - (Math.round(0.35 * x + 90))) < 7 || Math.abs(y - (150 - Math.round(0.2 * x))) < 6;
    if (branch && x > 100 && x < 800) return [70, 45, 25];
    if (y > 430) return [60 + ((x * 7) % 40), 130 + ((y * 3) % 40), 60];
    return [100 + Math.round(x / 12), 150 + Math.round(y / 8), 215];
  });
}
/** Фото замены 300×200: градиентная вывеска. */
function replacementPng() {
  return makePng(300, 200, (x, y) => [
    40 + Math.round(x * 0.5), 60 + Math.round(y * 0.6), 170 - Math.round(x * 0.2),
  ]);
}
/** Синтетическое фото 900×600 с прямоугольным щитом (для автопоиска 4.3). */
function billboardPng() {
  return makePng(900, 600, (x, y) => {
    if (x >= 174 && x <= 666 && y >= 74 && y <= 366 && !(x >= 180 && x <= 660 && y >= 80 && y <= 360)) {
      return [25, 25, 25]; // рамка щита
    }
    if (x >= 180 && x <= 660 && y >= 80 && y <= 360) {
      if (x >= 200 && x <= 350 && y >= 100 && y <= 190) return [190, 40, 40];
      if (x >= 380 && x <= 630 && y >= 290) return [60, 130, 30];
      if (x >= 380 && x <= 630 && ((y - 110) % 38) <= 20 && y >= 110 && y <= 270) return [60, 60, 60];
      return [180, 220, 235];
    }
    if (y > 380) return [70, 80, 90];
    return [Math.max(0, 150 - Math.round(y / 6)), Math.max(0, 180 - Math.round(y / 8)), Math.max(0, 210 - Math.round(y / 12))];
  });
}

/* ─── запуск временного сервера ─── */
async function freePort() {
  return await new Promise((res, rej) => {
    const s = createServer();
    s.once('error', rej);
    s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); });
  });
}
function findPython() {
  const cands = [process.env.PYTHON, join(ROOT, '.venv', 'bin', 'python'), 'python3'];
  for (const c of cands) if (c && (c === 'python3' || existsSync(c))) return c;
  return 'python3';
}
async function startServer() {
  if (process.env.E2E_BASE_URL) {
    return { base: process.env.E2E_BASE_URL.replace(/\/$/, ''), stop: async () => {} };
  }
  const tempDir = mkdtempSync(join(tmpdir(), 'albion-e2e-'));
  const port = await freePort();
  const base = `http://127.0.0.1:${port}`;
  let log = '';
  const proc = spawn(findPython(), [
    '-m', 'uvicorn', 'server.main:app', '--host', '127.0.0.1', '--port', String(port),
  ], {
    cwd: ROOT,
    env: {
      ...process.env,
      STUDIO_TEMP: tempDir,
      COMFYUI_URL: 'http://127.0.0.1:59999',
      STUDIO_GPU_CONCURRENCY: '1',
      // E2E детерминированно проверяет контурный fallback без загрузки 50 МБ ONNX.
      STUDIO_SHIELD_MODEL: join(ROOT, 'models', '.e2e-no-model.onnx'),
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  proc.stdout.on('data', d => { log = (log + d).slice(-4000); });
  proc.stderr.on('data', d => { log = (log + d).slice(-4000); });
  const stop = async () => {
    try { proc.kill('SIGTERM'); } catch { /* уже завершён */ }
    await sleep(150);
    try { rmSync(tempDir, { recursive: true, force: true }); } catch { /* ок */ }
  };
  const deadline = Date.now() + 40000;
  for (;;) {
    if (proc.exitCode != null) {
      await stop();
      throw new Error(`Сервер завершился (код ${proc.exitCode}):\n${log}`);
    }
    try {
      const r = await fetch(base + '/healthz');
      if (r.ok) break;
    } catch { /* ещё не поднялся */ }
    if (Date.now() > deadline) {
      await stop();
      throw new Error(`Сервер не поднялся за 40 с:\n${log}`);
    }
    await sleep(250);
  }
  return { base, stop, tempDir };
}

/* ─── сценарий ─── */
let failures = 0;
function ok(cond, msg) {
  if (cond) { console.log('  ✓', msg); }
  else { failures++; console.error('  ✗', msg); }
}
function findChrome() {
  const cands = [
    process.env.E2E_CHROME,
    '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium', '/usr/bin/chromium-browser',
  ].filter(Boolean);
  for (const c of cands) if (existsSync(c)) return c;
  try {
    const p = chromium.executablePath();
    if (p && existsSync(p)) return p;
  } catch { /* нет браузера в кэше */ }
  return undefined;
}

async function run(page, base) {
  const errors = [];
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => { if (m.type() === 'error') errors.push('console: ' + m.text()); });

  await page.goto(base + '/', { waitUntil: 'networkidle' });
  await page.evaluate(() => localStorage.clear());
  await page.reload({ waitUntil: 'networkidle' });

  /* 1. Бренд, онбординг, начальные состояния */
  ok((await page.title()).includes('Фотомонтаж'), 'title содержит бренд «Фотомонтаж»');
  ok(await page.isVisible('#onboard'), 'онбординг показан при первом заходе');
  await page.click('#btnOnboardClose');
  ok(!(await page.isVisible('#onboard')), 'онбординг закрывается');
  ok(await page.evaluate(() => localStorage.getItem('studio.onboard') === '1'), 'факт показа сохранён в localStorage');
  await page.click('#btnHelp');
  ok(await page.isVisible('#onboard'), 'кнопка «?» снова открывает онбординг');
  await page.click('#btnOnboardClose');
  ok(await page.evaluate(() => document.getElementById('onboard').hidden), 'онбординг скрыт');
  ok(await page.isHidden('#timeline') && await page.isHidden('#compareCtl'), 'таймлайн и сравнение скрыты до работы');

  /* 2. Загрузка исходника */
  await page.setInputFiles('#fileSource', { name: 'source.png', mimeType: 'image/png', buffer: sourcePng() });
  await page.waitForFunction(() => document.getElementById('srcInfo').textContent.includes('900×600'), null, { timeout: 15000 });
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'ИСХОДНИК');
  const sid = await page.locator('#chipSession').textContent();
  ok(!!sid && sid.length > 10, `сессия создана: ${sid}`);
  ok(await page.isHidden('#dropzone'), 'dropzone скрыт после загрузки');
  ok(!(await page.isVisible('#timeline')), 'таймлайн скрыт до первого шага');

  const box = await page.locator('#cvUi').boundingBox();
  const drag = async (x0, y0, x1, y1) => {
    await page.mouse.move(box.x + box.width * x0, box.y + box.height * y0);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width * x1, box.y + box.height * y1, { steps: 6 });
    await page.mouse.up();
  };

  /* 3. Маска + защита → OpenCV-инпейнт */
  await page.click('#toolBrush');
  await drag(0.55, 0.32, 0.72, 0.36);
  ok(await page.isEnabled('#btnRunMask'), 'кнопка «Убрать объекты» активна после штриха маски');
  ok(await page.isEnabled('#btnUndo'), 'undo штрихов активен');
  await page.click('#toolProtect');
  ok(await page.locator('#toolProtect').evaluate(el => el.classList.contains('active')), 'выбран инструмент защиты');
  await drag(0.30, 0.52, 0.42, 0.55);
  ok(await page.isEnabled('#btnClearMask'), 'clear mask активен при наличии штрихов');
  await page.click('#btnRunMask');
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'ОЧИЩЕНО', null, { timeout: 30000 });
  await page.waitForFunction(() => document.getElementById('busy').hidden, null, { timeout: 15000 });
  ok(await page.isVisible('#timeline'), 'таймлайн показан после очистки');
  ok((await page.locator('#timelineTrack .tl-step').count()) === 2, 'в таймлайне 2 шага: исходник + очистка');
  ok(await page.isEnabled('#btnCleanUndo'), 'undo очистки доступен');
  ok(await page.isVisible('#cleanHistory'), 'блок истории очистки виден');

  /* 4. Таймлайн: переход на шаг 0 и обратно на 1 */
  await page.click('#timelineTrack .tl-step[data-index="0"]');
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'ИСХОДНИК', null, { timeout: 15000 });
  ok(await page.isDisabled('.slot[data-view="cleaned"]'), 'на шаге 0 слот cleaned заблокирован');
  ok((await page.locator('#timelineTrack .tl-step.active').getAttribute('data-index')) === '0', 'шаг 0 активен');
  await page.click('#timelineTrack .tl-step[data-index="1"]');
  await page.waitForFunction(() => document.querySelector('#timelineTrack .tl-step.active')?.dataset.index === '1', null, { timeout: 15000 });
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'ОЧИЩЕНО', null, { timeout: 15000 });
  ok(true, 'переход по таймлайну 0 ↔ 1 работает');

  /* 5. Замена → композит */
  await page.setInputFiles('#fileRepl', { name: 'repl.png', mimeType: 'image/png', buffer: replacementPng() });
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'РЕЗУЛЬТАТ', null, { timeout: 20000 });
  await page.waitForFunction(() => document.getElementById('busy').hidden, null, { timeout: 15000 });
  ok(await page.isEnabled('#btnExport2'), 'экспорт доступен после композита');
  ok(await page.isVisible('#compareCtl'), 'панель сравнения видна после композита');

  /* 6. Геометрия щита: клавиатура, ошибка перетаскивания, упорядочивание */
  await page.locator('#cvUi').focus();
  await page.keyboard.press('2');
  let ci = await page.locator('#cornerInfo').textContent();
  ok(ci.includes('Угол 2') && ci.includes('TR'), 'клавиша 2 выбирает угол TR');
  await page.keyboard.press('ArrowRight');
  await page.waitForFunction(prev => document.getElementById('cornerInfo').textContent !== prev, ci);
  ci = await page.locator('#cornerInfo').textContent();
  ok(ci.includes('Угол 2'), 'стрелка сдвигает активный угол');
  await page.keyboard.press('Tab');
  ci = await page.locator('#cornerInfo').textContent();
  ok(ci.includes('Угол 3'), 'Tab переводит на следующий угол');
  await page.keyboard.press('Shift+Tab');
  ci = await page.locator('#cornerInfo').textContent();
  ok(ci.includes('Угол 2'), 'Shift+Tab возвращает на предыдущий угол');

  await page.click('#btnQuadReset');
  await page.waitForTimeout(550);
  const vb = await page.locator('#viewport').boundingBox();
  const k = Math.min((vb.width - 28) / 900, (vb.height - 28) / 600);
  const ox = (vb.width - 900 * k) / 2, oy = (vb.height - 600 * k) / 2;
  const ar = (200 / 300) * (900 / 600);
  let w = 0.62, h = w * ar;
  if (h > 0.7) { h = 0.7; w = h / ar; }
  const tl = [0.5 - w / 2, 0.5 - h / 2], tr = [0.5 + w / 2, 0.5 - h / 2];
  const sx = nx => vb.x + ox + nx * 900 * k, sy = ny => vb.y + oy + ny * 600 * k;
  await page.mouse.move(sx(tl[0]), sy(tl[1]));
  await page.waitForTimeout(120);
  await page.mouse.down();
  await page.mouse.move(sx(tr[0] + 0.25), sy(tr[1] + 0.2), { steps: 6 });
  await page.waitForTimeout(150);
  ok(await page.isVisible('#quadAlert'), 'невалидное перетаскивание угла показывает предупреждение');
  await page.mouse.up();
  await page.click('#btnQuadOrder');
  await page.waitForFunction(() => document.getElementById('quadAlert').hidden, null, { timeout: 5000 });
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'РЕЗУЛЬТАТ', null, { timeout: 15000 });
  ok(true, '«Упорядочить» сбрасывает предупреждение и пересобирает результат');

  /* 7. Параметры: слайдеры, undo/redo, сброс, пресеты */
  const setRange = async (id, v) => page.evaluate(([rid, val]) => {
    const el = document.getElementById(rid); el.value = String(val);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  }, [id, v]);
  ok((await page.locator('#valColor').textContent()) === '0%', 'цвет по умолчанию 0% (только яркость)');
  await setRange('rngLight', 80);
  ok((await page.locator('#valLight').textContent()) === '80%', 'слайдер яркости обновляет подпись');
  ok(await page.isEnabled('#btnParamUndo'), 'undo параметров активен после изменения');
  await page.click('#btnParamUndo');
  ok(await page.inputValue('#rngLight') === '55', 'undo параметров возвращает 55%');
  await page.click('#btnParamRedo');
  ok(await page.inputValue('#rngLight') === '80', 'redo параметров возвращает 80%');
  await page.fill('#presetName', 'Тёплый вечер');
  await page.click('#btnPresetSave');
  await page.waitForFunction(() => [...document.querySelectorAll('#presetSel option')].some(o => o.value === 'Тёплый вечер'), null, { timeout: 10000 });
  await setRange('rngLight', 30);
  await page.selectOption('#presetSel', 'Тёплый вечер');
  await page.click('#btnPresetApply');
  ok(await page.inputValue('#rngLight') === '80', 'пресет восстанавливает сохранённые параметры');
  await page.selectOption('#statsSel', 'surround');
  await page.waitForFunction(() => document.getElementById('renderDot')?.hidden !== false, null, { timeout: 10000 }).catch(() => {});
  await page.selectOption('#statsSel', 'mix');
  await page.selectOption('#presetSel', 'Тёплый вечер');
  await page.click('#btnPresetDel');
  await page.waitForFunction(() => ![...document.querySelectorAll('#presetSel option')].some(o => o.value === 'Тёплый вечер'), null, { timeout: 10000 });
  ok(true, 'пресет сохранён, применён и удалён');
  await page.click('#btnParamsReset');
  ok(await page.inputValue('#rngLight') === '55' && (await page.locator('#valColor').textContent()) === '0%', 'сброс параметров к дефолтам');

  /* 8. Сравнение «до/после» и выбор базы */
  await page.click('#btnCompare');
  ok(await page.locator('#btnCompare').evaluate(el => el.classList.contains('active')), 'сравнение включается');
  await page.selectOption('#compareBaseSel', 'cleaned');
  await page.waitForTimeout(200);
  await page.click('#btnCompare');
  ok(!(await page.locator('#btnCompare').evaluate(el => el.classList.contains('active'))), 'сравнение выключается');
  ok(await page.isEnabled('#compareBaseSel option[value="cleaned"]') !== false, 'база «очищенное» доступна');

  /* 9. Экспорт PNG */
  await page.selectOption('#fmtSel', 'png');
  const [download] = await Promise.all([
    page.waitForEvent('download', { timeout: 30000 }),
    page.click('#btnExport2'),
  ]);
  const fpath = await download.path();
  const size = fpath ? statSync(fpath).size : 0;
  ok(/\.png$/i.test(download.suggestedFilename()), `экспорт отдаёт PNG (${download.suggestedFilename()})`);
  ok(size > 2000, `файл экспорта не пустой (${size} байт)`);

  /* 10. Восстановление сессии после перезагрузки */
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForFunction(() => document.getElementById('srcInfo').textContent.includes('900×600'), null, { timeout: 15000 });
  await page.waitForFunction(() => !document.getElementById('timeline').hidden, null, { timeout: 15000 });
  await page.waitForFunction(() => !document.getElementById('compareCtl').hidden, null, { timeout: 15000 });
  ok((await page.locator('#timelineTrack .tl-step').count()) === 2, 'таймлайн восстановлен после перезагрузки');
  ok((await page.locator('#presetSel option').count()) === 1, 'список пресетов восстановлен (пуст)');
  ok((await page.locator('#chipSession').textContent()) === sid, 'сессия восстановлена из localStorage');

  /* 11. Новая сессия */
  await page.click('#btnNew');
  await page.waitForSelector('#confirmBox:not([hidden])');
  await page.click('#confirmOk');
  await page.waitForFunction(() => document.getElementById('srcInfo').textContent === '—', null, { timeout: 10000 });
  ok(await page.isVisible('#dropzone'), 'новая сессия показывает dropzone');
  ok(await page.isHidden('#timeline'), 'новая сессия очищает таймлайн');
  ok(await page.evaluate(() => localStorage.getItem('studio.sid') === null), 'новая сессия очищает сохранённый sid');

  /* 12. Автопоиск щита (4.3): quad до загрузки замены и его переиспользование */
  await page.setInputFiles('#fileSource', { name: 'billboard.png', mimeType: 'image/png', buffer: billboardPng() });
  await page.waitForFunction(() => document.getElementById('srcInfo').textContent.includes('900×600'), null, { timeout: 15000 });
  await page.waitForFunction(() => !document.getElementById('btnQuadAuto').disabled, null, { timeout: 10000 });
  ok((await page.locator('#btnQuadAuto').textContent()).includes('Найти щит'), 'кнопка «Найти щит» доступна после загрузки исходника');
  await page.click('#btnQuadAuto');
  await page.waitForFunction(() => [...document.querySelectorAll('#toasts .toast .tmsg')].some(el => el.textContent.includes('Щит найден')), null, { timeout: 15000 });
  ok(await page.isEnabled('#btnQuadAuto'), 'автопоиск завершён и кнопка снова активна');
  const autoCorner = await page.locator('#cornerInfo').textContent();
  ok(autoCorner.includes('Угол 1') && /x (19|20)\.\d%/.test(autoCorner) && /y (13|14)\.\d%/.test(autoCorner), `найден quad щита: ${autoCorner}`);
  await page.setInputFiles('#fileRepl', { name: 'repl.png', mimeType: 'image/png', buffer: replacementPng() });
  await page.waitForFunction(() => document.getElementById('viewBadge').textContent === 'РЕЗУЛЬТАТ', null, { timeout: 20000 });
  await page.waitForFunction(() => document.getElementById('busy').hidden, null, { timeout: 15000 });
  const autoToasts = await page.locator('#toasts .toast .tmsg').allTextContents();
  ok(autoToasts.some(t => t.includes('щит найден автоматически')), 'загрузка замены сохраняет найденный quad без сброса по центру');

  ok(errors.length === 0, 'нет ошибок консоли/страницы' + (errors.length ? ': ' + errors.join(' | ') : ''));
}

async function main() {
  const { base, stop } = await startServer();
  let browser;
  try {
    browser = await chromium.launch({
      executablePath: findChrome(),
      headless: true,
      args: ['--no-sandbox'],
    });
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
    const page = await ctx.newPage();
    console.log(`E2E: ${base}`);
    await run(page, base);
  } finally {
    if (browser) await browser.close().catch(() => {});
    await stop();
  }
  if (failures) {
    console.error(`E2E FAILED: ${failures} проверка(и) не прошла`);
    process.exit(1);
  }
  console.log('E2E PASSED');
}

main().catch(e => { console.error(e); process.exit(1); });
