# Архитектура проекта «Фотомонтаж» (`albion-shop`)

> Объект анализа — базовая версия **v0.1** («Щит·Студия»), извлечённая из чата
> `chat-export-1797806713754.json` (файлы `server/*`, `web/*`, `Dockerfile`, `docker-compose*.yml`).
> Код не изменялся; данный документ описывает его фактическое устройство.
> Все ссылки на строки даны по файлам в этом репозитории.

## 1. Резюме

«Фотомонтаж» — монолитное веб-приложение из двух частей:

- **Backend** — Python 3.11+, FastAPI + Uvicorn. Один процесс, без БД и брокеров.
  Хранит рабочие файлы сессий в каталогах `temp/<sid>/`, а метаданные сессий — в оперативной памяти.
  Тяжёлая обработка изображений выполняется в этом же процессе: OpenCV/NumPy, опционально LaMa (PyTorch/CUDA),
  а для режима текстового промта — по HTTP к внешнему **ComfyUI**.
- **Frontend** — SPA без сборщика и фреймворков: `index.html` + `style.css` + `app.js` (~670 строк).
  Рисование маски и перетаскивание углов щита сделаны на трёх наложенных `<canvas>` (изображение / маска / UI).

Назначение v0.1 — два сценария для одного пользователя:
удалить объекты (ветки) с фото рекламного щита и заменить рекламное изображение на щите,
подогнав перспективу, цвет, освещение, зерно и резкость.

## 2. Контекст и границы

```
        ┌──────────────────────────┐
        │  Браузер пользователя    │
        │  SPA (HTML/CSS/JS)       │
        └────────────┬─────────────┘
                     │ HTTP (fetch / XHR), один origin :8000
                     ▼
        ┌──────────────────────────┐        HTTP :8188        ┌────────────────────┐
        │  FastAPI / Uvicorn       │─────────────────────────▶│  ComfyUI (внешний) │
        │  server/main.py          │  /upload, /prompt,       │  SD/SDXL чекпойнт  │
        │  ├─ server/pipeline.py   │  /history, /view         │  + GPU             │
        │  │   OpenCV, NumPy       │                          └────────────────────┘
        │  │   опц. LaMa (PyTorch) │
        │  └─ server/comfy.py      │
        └────────────┬─────────────┘
                     │ чтение/запись
                     ▼
        ┌──────────────────────────┐
        │  Файловая система        │
        │  temp/<sid>/*.png|jpg    │
        └──────────────────────────┘
```

| Входит в v0.1 | Не входит (границы) |
|---|---|
| Одно фото щита за сессию, одна замена, один прямоугольный (в перспективе) щит | Несколько щитов/слоёв, пакетная обработка |
| Маска кистью/ластиком на клиенте, инпейнтинг LaMa/OpenCV по маске | Автосегментация (SAM), защитная маска для проводов |
| Текстовый промт через ComfyUI (img2img или inpaint по той же маске) | Собственные диффузионные модели, очередь задач |
| Перспективная вставка по 4 точкам, цвет/свет/зерно/блюр/растушёвка | Автопоиск углов щита, учёт окклюзий (провода поверх щита) |
| Экспорт PNG/JPEG в полном разрешении | Аккаунты, история, шаринг, биллинг |
| — | Аутентификация, лимиты, TTL очистка, мониторинг |

## 3. Технологический стек

| Слой | Технологии |
|---|---|
| Backend | Python, FastAPI, Uvicorn, `python-multipart`, Starlette (`FileResponse`, `StaticFiles`, `run_in_threadpool`) |
| Обработка изображений | OpenCV (`opencv-python-headless`), NumPy, Pillow; опционально `torch` + `simple-lama-inpainting` |
| HTTP-клиент | `httpx` (async) для ComfyUI |
| Frontend | Vanilla JS (IIFE, `'use strict'`), Canvas 2D, Fetch/XHR, ResizeObserver, Pointer Events; шрифты Google Fonts |
| Генерация | ComfyUI HTTP API (workflow: `CheckpointLoaderSimple`, `KSampler`, `VAEDecode`, `VAEEncodeForInpaint`) |
| Упаковка | Docker (`python:3.11-slim`), Docker Compose, GPU-оверлей (`deploy.resources.reservations.devices`) |
| Тесты/CI | отсутствуют |

## 4. Карта репозитория

| Файл | Строк | Роль |
|---|---:|---|
| `server/pipeline.py` | 176 | Чистые функции обработки: загрузка/нормализация, инпейнтинг, композитинг |
| `server/comfy.py` | 109 | Асинхронный клиент ComfyUI: health-check, выбор модели, загрузка изображений, сборка workflow, опрос результата |
| `server/main.py` | 278 | FastAPI-приложение, 11 эндпоинтов, хранение сессий, раздача файлов и статики |
| `server/requirements.txt` | 7 | Зависимости без верхних границ версий (кроме `numpy<3`) |
| `server/__init__.py` | 0 | Пакет |
| `web/index.html` | 227 | Разметка: топбар, сцена с тремя canvas, киноплёнка миниатюр, правая панель из 4 секций, модалка, тосты |
| `web/style.css` | 275 | Тёмная тема, адаптив (1080/640 px), `prefers-reduced-motion` |
| `web/app.js` | 670 | Всё клиентское состояние и логика |
| `Dockerfile` | 22 | Образ на `python:3.11-slim`, опциональная установка LaMa по `ARG INSTALL_LAMA=1` |
| `docker-compose.yml` | 17 | Сервис `studio`, порт 8000, volume `./temp:/app/temp`, `host.docker.internal` |
| `docker-compose.gpu.yml` | 20 | Оверлей: `INSTALL_LAMA=1`, reservation GPU, volume `lama-cache` |
| `README.md` | 39 | Исходное описание v0.1 (пайплайн, запуск, переменные окружения); в репозитории расширен навигацией по `docs/` |

Итого ~1887 строк исходной версии v0.1 (без `docs/`).

## 5. Общая архитектура

```
┌──────────────────────────── web/ (SPA) ─────────────────────────────┐
│ S: состояние (sid, режим, штрихи маски, quad, params, view, busy)   │
│ IMG: HTMLImageElement для source/cleaned/replacement/result         │
│ V: геометрия вписывания кадра (vw,vh,k,ox,oy,iw,ih)                 │
│                                                                      │
│  cvBase  — текущий view + «до/после»                                 │
│  cvPaint — маска (штрихи, масштабируются из координат изображения)   │
│  cvUi    — углы/направляющие щита, курсор кисти, разделитель сравнения│
│                                                                      │
│  rAF-цикл drawUi() → pointer events → действия → HTTP API            │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ /api/... , /files/...
┌───────────────────────────────▼──────────────────────────────────────┐
│ server/main.py                                                        │
│  SESSIONS: {sid → {dir: Path, quad: list|None, params: dict}}         │
│  ├─ GET  /api/caps                возможности (LaMa, CUDA, ComfyUI)   │
│  ├─ POST /api/s                   создать сессию (upload source)      │
│  ├─ POST /api/s/{sid}/repl        upload replacement                  │
│  ├─ POST /api/s/{sid}/inpaint     маска + OpenCV/LaMa (sync)          │
│  ├─ POST /api/s/{sid}/inpaint-prompt  промт → comfy.generate (async)  │
│  ├─ POST /api/s/{sid}/compose     предпросмотр 1400 px → preview.jpg  │
│  ├─ GET  /api/s/{sid}/export      пересчёт в полном разрешении        │
│  ├─ GET  /api/s/{sid}/export-cleaned                                  │
│  ├─ POST /api/s/{sid}/clean-reset, /clean-undo                        │
│  ├─ GET  /files/{sid}/{name}      whitelist имён файлов               │
│  └─ mount / → web/ (StaticFiles, html=True)                           │
│                                                                        │
│ server/pipeline.py                     server/comfy.py                │
│  save_upload, imread/imwrite            alive, pick_model, _upload,    │
│  inpaint → _inpaint_lama | cv2.inpaint  generate (workflow + poll)     │
│  compose (homography + color/light +    │ httpx                          │
│           grain/blur/feather/opacity)   ▼                              │
│                                         ComfyUI                         │
└────────────────────────────────────────────────────────────────────────┘
```

Ключевые архитектурные решения:

1. **Всё состояние сессии живёт в одном процессе.** `SESSIONS` — обычный `dict` (`main.py:32`). Файлы — источник правды для пикселей, но не для метаданных (`quad`, `params`).
2. **Обработка синхронная, внутри HTTP-запроса.** Эндпоинты объявлены как `def`, поэтому FastAPI выполняет их в пуле потоков (AnyIO); ComfyUI-эндпоинт — `async def` и ждёт внешний сервис асинхронно. Очереди задач, job id и прогресса нет.
3. **Фронтенд без сборки.** Один IIFE-скрипт, глобальное изменяемое состояние `S`, ручной DOM-рендер. Предпросмотр композитинга считается на сервере, клиент только рисует маску/углы и запрашивает `compose`.
4. **Разделение ответственности выдержано:** `pipeline.py` не знает про HTTP, `comfy.py` — про изображения (принимает/отдаёт байты PNG), `main.py` — оркестрация и валидация. Это сильная сторона базы.
5. **Graceful degradation:** без LaMa работает OpenCV, без ComfyUI — режим маски; UI показывает статус движков чипами (`/api/caps`).

## 6. Сессии и хранилище

### 6.1. Каталог сессии

```
temp/<YYYY-MM-DD_HH-MM-SS>_<4 hex>/
├── source.png          # исходник после EXIF-транспонирования, альфа→белый, ≤4096 px по длинной стороне
├── replacement.png     # новое изображение для щита (те же нормализации)
├── mask.png            # последняя применённая маска (после дилатации), 0/255
├── cleaned.png         # результат удаления объектов (LaMa/OpenCV/ComfyUI), база для композита
├── cleaned.prev.png    # копия cleaned.png перед очередным инпейнтом (пишется, но не используется)
├── cleaned.undo.png    # копия cleaned.png перед clean-reset (для clean-undo)
├── preview.jpg         # последний предпросмотр композита (≤ STUDIO_PREVIEW=1400 px, quality 88)
└── result.png|jpeg     # экспорт, создаётся при GET .../export
```

- `source.png` и `replacement.png` — всегда PNG (нормализация в `pipeline.save_upload`, `pipeline.py:34-50`); исходный формат (JPG/WebP) теряется, файлы крупнее.
- Имя сессии (`sid`) = метка времени + 4 hex-символа; проверяется regex `^[0-9A-Za-z_\-]+$` и наличием в `SESSIONS` (`main.py:29, 36-39`), что закрывает path traversal.
- Перечень отдаваемых файлов ограничен белым списком `ALLOWED` (`main.py:30`): `source.png`, `cleaned.png`, `replacement.png`, `preview.jpg`, `mask.png`. `result.*`, `cleaned.prev.png`, `cleaned.undo.png` через `/files/` недоступны.
- **Персистентности нет:** после перезапуска процесса каталоги на диске остаются, но `SESSIONS` пуст → все `/api/s/{sid}/*` и `/files/{sid}/*` отвечают 404. Очистки по TTL/квоте нет.

### 6.2. Состояние в памяти

```python
SESSIONS[sid] = {
    "dir": Path(TEMP / sid),
    "quad": [[x,y] × 4] | None,   # нормализованные координаты [TL, TR, BR, BL]
    "params": {"color":70, "light":55, "grain":30, "blur":0.6, "feather":6, "opacity":100},
}
```

`quad` и `params` обновляются только в `POST /compose` (`main.py:201`) и затем используются в `GET /export` (`main.py:226`). Это делает экспорт зависимым от последнего дошедшего запроса композитинга (см. `docs/REVIEW.md`, F-01).

## 7. Backend

### 7.1. `server/main.py` — API-слой

| Метод и путь | Строка | Вход | Выход / побочный эффект | Исполнение |
|---|---:|---|---|---|
| `GET /api/caps?force=0` | 91 | — | `{lama, cuda, comfyui, comfyui_model, comfyui_url}`; опрос ComfyUI `/system_stats` (кэш 10 с) | async |
| `POST /api/s` | 106 | multipart `file` | создаёт `temp/<sid>/source.png`, регистрирует сессию; `{sid,width,height,dir,url}` | sync (threadpool) |
| `POST /api/s/{sid}/repl` | 122 | multipart `file` | `replacement.png`; `{width,height,url}` | sync |
| `POST /api/s/{sid}/inpaint` | 133 | JSON `{mask: dataURL, engine: "opencv"\|"lama", dilate: 0…40}` | маска декодируется, ресайзится к базе, дилатируется; `cleaned.png`; `{url, ms, engine, note}` | sync |
| `POST /api/s/{sid}/inpaint-prompt` | 155 | JSON `{prompt, steps 4…60, denoise 0.3…1, seed, dilate, mask?}` | при наличии маски — inpaint, иначе полный img2img; `cleaned.png`; `{url,ms,width,height}` | async (ждёт ComfyUI) |
| `POST /api/s/{sid}/compose` | 193 | JSON `{quad, params}` | нормализует вход, сохраняет `quad/params` в сессию, рендерит `preview.jpg` (≤1400 px) | sync |
| `GET /api/s/{sid}/export?fmt=png\|jpeg` | 217 | — | пересчёт композита в полном разрешении из `cleaned/source` + `replacement.png`, пишет `result.*`, отдаёт файл | sync |
| `GET /api/s/{sid}/export-cleaned` | 237 | — | отдаёт `cleaned.png` | sync |
| `POST /api/s/{sid}/clean-reset` | 246 | — | `cleaned.png` → `cleaned.undo.png`, удаляет `cleaned.png` | sync |
| `POST /api/s/{sid}/clean-undo` | 256 | — | возвращает `cleaned.undo.png` → `cleaned.png` | sync |
| `GET /files/{sid}/{name}` | 266 | — | whitelist, `Cache-Control: no-store` | sync |
| `GET /*` | 278 | — | `StaticFiles(web/, html=True)` | — |

Валидация: `clean_quad` (4 точки, clamp в `[-1, 2]`), `clean_params` (clamp по диапазонам), `decode_mask` (data-URL PNG → L-канал → resize к базе → бинаризация `>127`), лимит загрузки 40 МБ (`main.py:47-53`). Ошибки валидации — `HTTPException` с русским `detail`.

### 7.2. `server/pipeline.py` — обработка изображений

**`save_upload(raw, path)`** (`pipeline.py:34-50`)
Pillow открывает байты → `ImageOps.exif_transpose` → прозрачность сводится на белый фон → RGB → уменьшение до `MAX_SIDE=4096` по длинной стороне → сохранение PNG. Возвращает `(w, h)`.

**`inpaint(img, mask, engine)`** (`pipeline.py:72-81`)
- `engine="lama"`: если импорт `simple_lama_inpainting` доступен — `_inpaint_lama`, иначе fallback на OpenCV с предупреждением `note`.
- OpenCV: `cv2.inpaint(..., INPAINT_TELEA)`, радиус `max(3, max(H,W)/700)`.

**`_inpaint_lama(img, mask)`** (`pipeline.py:84-108`)
- Если сторона > `LAMA_SIDE=2048` — изображение и маска (nearest) уменьшаются, результат LaMa апскейлится обратно (INTER_CUBIC) и смешивается с оригиналом по размытой маске (гауссиан σ=1.5), т.е. вне маски остаются оригинальные пиксели.
- Если сторона ≤ 2048 — возвращается выход `SimpleLama` как есть (обратное наложение оригинала не выполняется).
- Доступ к модели сериализован глобальной `threading.Lock`; модель `SimpleLama` лениво создаётся при первом вызове (веса скачиваются при этом в `~/.cache/torch`).

**`compose(base, repl, quad, p, scale)`** (`pipeline.py:111-176`) — 7 стадий:

1. `quad` (нормализованные `[TL,TR,BR,BL]`) → пиксельные координаты в `base`.
2. `cv2.getPerspectiveTransform(src=углы repl, dst=quad)` и `warpPerspective` на холст `base`.
3. Бинарная маска области `fillPoly`; проверка площади (`contourArea < 25` → `ValueError`).
4. **Цвет** (`color`, 0…100): перенос среднего и СКО в LAB по пикселям внутри quad (метод Reinhard), сила переноса линейно интерполируется коэффициентом `k_color`. Опорная статистика — старый щит в `base[sel]`.
5. **Освещение** (`light`, 0…100): `shade = L_base / GaussianBlur(L_base·m)/GaussianBlur(m)` (σ = max(W,H)/45, clamp 0.45…1.7) умножает L вставки с коэффициентом `k_light`. Переносит неравномерность подсветки/затенения старого щита.
6. **Резкость и зерно**: гауссиан `blur` (px × `scale`); шум с σ = `grain × clip(std(high-pass(base)[sel]), 1.5, 10)`, фиксированный seed `7`.
7. **Смешивание**: маска quad размывается на `feather × scale`, умножается на `opacity`; `out = base·(1−α) + warped·α`.

Все попиксельные параметры (blur, feather) масштабируются на `scale`, чтобы предпросмотр и экспорт были визуально согласованы. `color`/`light` считаются в долях, поэтому тоже инвариантны к масштабу (σ освещения задана долей стороны). Зерно и точность статистик зависят от масштаба.

### 7.3. `server/comfy.py` — клиент ComfyUI

- Конфигурация из env: `COMFYUI_URL` (по умолчанию `http://127.0.0.1:8188`), `COMFYUI_CHECKPOINT`, `COMFYUI_NEGATIVE`.
- `alive(force)` — `GET {URL}/system_stats`, таймаут 2 с, кэш 10 с.
- `pick_model()` — env → кэш → первый элемент списка `CheckpointLoaderSimple.ckpt_name` (алфавитный порядок ComfyUI; семантически случайная модель).
- `generate(base_png, mask_png, prompt, steps, denoise, seed, timeout=240)`:
  - `POST /upload/image` (multipart, `overwrite=true`, имена **фиксированные**: `shield_src.png`, `shield_mask.png`);
  - сборка JSON-workflow:
    `CheckpointLoaderSimple → CLIPTextEncode(pos/neg) + LoadImage → [LoadImageMask + VAEEncodeForInpaint | VAEEncode] → KSampler(dpmpp_2m/karras, cfg 7) → VAEDecode → SaveImage("shield_studio")`;
  - `POST /prompt` → `prompt_id`; опрос `GET /history/{pid}` раз в секунду; статус `error` → исключение; первый output-образ `type=="output"` скачивается через `GET /view`; по истечении `timeout` → `TimeoutError`.
- В `main.py` таймаут не настраивается (жёсткие 240 с), `COMFYUI_CHECKPOINT` не выбирается из UI, разные workflow (FLUX и т.п.) не поддерживаются.

## 8. Frontend (`web/`)

### 8.1. Состояние и геометрия

- `S` (`app.js:5-13`): `sid`, размеры, `mode` (`mask|prompt|shield`), `tool` (`brush|eraser`), `brushSize`, `maskOpacity`, `dilate`, `strokes[]` (каждый штрих — `{tool, size, pts:[[x,y]…]}` в координатах исходного изображения), `quad[4]` в долях кадра, `view` (`source|cleaned|replacement|result`), `params`, `steps`, `busy`, `guides`, `compare`.
- `IMG` — загруженные `Image` для четырёх представлений; `V` — параметры вписывания кадра (`fitView`: `k`, `ox`, `oy`, `iw`, `ih`), `CAPS` — возможности сервера.
- Три canvas: `cvBase` (z-index 1), `cvPaint` (2, `pointer-events:none`), `cvUi` (3, принимает все события). Размеры в физических пикселях с `devicePixelRatio ≤ 2`; `ResizeObserver` пересчитывает и перерисовывает.

### 8.2. Маска

- Рисование: `pointerdown/move/up`; левая кнопка — выбранный инструмент, правая — всегда ластик; штрих хранится вектором точек; при move точки добавляются с шагом >1.2 px (в координатах изображения); отрисовка — `replayStrokes()` (круглые концы, для ластика `destination-out`).
- `maskDataURL()` (`app.js:154-179`): штрихи растеризуются на offscreen-canvas в чёрно-белую маску; **длинная сторона ограничена 2048 px** независимо от исходника (до 4096), результат уходит на сервер как PNG data-URL при нажатии «Убрать объекты»/«Убрать по промту».
- Сервер дополнительно дилатирует маску (`dilate`, по умолчанию 6 px) — это может «залезть» на соседние провода, если пользователь оставил зазор меньше 6 px.

### 8.3. Композит и live-предпросмотр

- После загрузки замены `initQuad()` ставит quad по центру (ширина 0.62 кадра, пропорции с учётом соотношения сторон замены) и включает режим `shield`. В этом режиме на `cvUi` рисуются 4 угла и пунктирная направляющая; перетаскивание угла — `clamp(…, -0.6…1.6)`, перетаскивание внутри — перенос всего quad; всё это вызывает `scheduleCompose()`.
- `scheduleCompose()` (`app.js:356-363`): троттлинг ~240 мс + хвостовой таймер 150 мс; `doCompose()` (`app.js:364-376`) отправляет `{quad, params}`, получает URL `preview.jpg`, нумерует запросы `reqSeq` (устаревшие ответы игнорируются на клиенте), после загрузки картинки переключает view на `result`. Сервер хранит последние `quad/params` в сессии.
- Сравнение «до/после»: на view `result` рисуется вертикальная шторка; левая часть — `IMG.source`, правая — результат; разделитель перетаскивается.
- Цикл `requestAnimationFrame` (`app.js:233`) постоянно перерисовывает `cvUi` (курсор, направляющие, разделитель).

### 8.4. Загрузки и ввод

- XHR-загрузка с прогрессом (`dzBar`, `topProgress`); drag&drop на вьюпорт (в режиме `shield` или с Shift — как замена) и на слот замены; вставка из буфера (`Ctrl+V`); клиентская проверка `image/*` и ≤40 МБ.
- «Киноплёнка» из четырёх слотов (`source`, `cleaned`, `replacement`, `result`) переключает view; бейдж показывает текущее представление.
- Клавиатура: `B`/`И` — кисть, `E`/`У` — ластик, `[`/`]` — размер кисти, `Ctrl+Z` — отменить штрих маски (без redo), `Esc`/`Enter` в модалке подтверждения.

### 8.5. Серверные возможности

`applyCaps()` (`app.js:645+`) при старте и по клику на чипы `LaMa`/`CUDA`/`ComfyUI` запрашивает `/api/caps?force=1`, выключает option `lama` при отсутствии, обновляет подсказку о ComfyUI. Внимание: подсказка собирается через `innerHTML` с именем модели, полученным от ComfyUI (`app.js:654`).

## 9. Основные сценарии (последовательности)

### A. Удаление веток маской

```
Пользователь → загружает фото → POST /api/s → save_upload → temp/<sid>/source.png
UI: вкладка «Маска», рисует штрихи (локально, S.strokes)
Клик «Убрать объекты» → maskDataURL() (≤2048 px) → POST /api/s/{sid}/inpaint
main.py: decode_mask → resize к base → dilate → pipeline.inpaint
   ├─ lama → _inpaint_lama (≤2048, lock, blend вне маски при downscale)
   └─ opencv → cv2.inpaint(TELEA)
main.py: cleaned.prev.png ← cleaned.png; mask.png; cleaned.png
UI: IMG.cleaned, S.cleaned=true, view=cleaned, слот, тост с временем
     если уже есть замена → scheduleCompose() (базой станет cleaned.png)
```

### B. Удаление по текстовому промту (ComfyUI)

```
UI: вкладка «Промт», текст, steps, denoise, seed; маска — если нарисована
POST /api/s/{sid}/inpaint-prompt
main.py: проверка comfy.alive(); чтение base_png (cleaned.png или source.png);
         если маска есть → decode_mask + dilate → PNG маски
comfy.generate: pick_model → upload shield_src.png (+shield_mask.png)
                → POST /prompt → poll /history/{pid} (1 c, timeout 240 c)
                → GET /view (output) → bytes
main.py: cleaned.prev.png ← cleaned.png; save_upload(result → cleaned.png)
UI: view=cleaned; при наличии замены → пересчёт композита
```

Важно: без маски это **полная перегенерация** фото (img2img, denoise 0.85), а не «локальная правка»; с маской используется обычный чекпойнт + `VAEEncodeForInpaint`.

### C. Замена рекламы на щите и экспорт

```
POST /api/s/{sid}/repl → replacement.png; UI: initQuad(), режим shield
Движение угла/слайдера → scheduleCompose (троттлинг) → POST /api/s/{sid}/compose
main.py: clean_quad, clean_params → SESSIONS[sid].quad/params;
         base = (cleaned.png | source.png), resize до ≤1400 px (k);
         pipeline.compose(base, repl, quad, params, scale=k) → preview.jpg
UI: IMG.result, view=result; «до/после»; слайдеры шлют compose повторно
Клик «Скачать» → GET /api/s/{sid}/export?fmt=png|jpeg
main.py: pipeline.compose(base_full, repl, сохранённые quad/params, scale=1.0)
         → result.<fmt> → FileResponse (attachment)
```

## 10. Конфигурация и развёртывание

| Переменная | Где читается | По умолчанию | Назначение |
|---|---|---|---|
| `STUDIO_TEMP` | `main.py:25` | `<repo>/temp` | каталог сессий (в контейнере `/app/temp`) |
| `STUDIO_PREVIEW` | `main.py:27` | `1400` | максимальная сторона предпросмотра, px |
| `COMFYUI_URL` | `comfy.py:10` | `http://127.0.0.1:8188` | адрес ComfyUI (в compose — `http://host.docker.internal:8188`) |
| `COMFYUI_CHECKPOINT` | `comfy.py:11` | пусто (первый из списка) | имя чекпойнта |
| `COMFYUI_NEGATIVE` | `comfy.py:12` | `blurry, low quality, artifacts, watermark, text, distorted` | негативный промт |

- `Dockerfile`: `python:3.11-slim`, установка `libglib2.0-0` и `requirements.txt`, `ARG INSTALL_LAMA=0` (при `1` — `pip install torch torchvision simple-lama-inpainting`), копирование `server/` и `web/`, `CMD uvicorn server.main:app --host 0.0.0.0 --port 8000` (один воркер). Запуск от root, без healthcheck, версии не зафиксированы.
- `docker-compose.yml`: сервис `studio`, `ports: 8000:8000`, volume `./temp:/app/temp`, `extra_hosts: host.docker.internal:host-gateway`.
- `docker-compose.gpu.yml`: `INSTALL_LAMA=1`, reservation NVIDIA GPU, volume `lama-cache:/root/.cache`.
- Веса LaMa скачиваются при первом инпейнте (нужен интернет либо заранее заполненный volume).
- Для локального запуска: venv, `pip install -r server/requirements.txt`, `uvicorn server.main:app`. Требуется Python с поддержкой `X | None` (3.10+, в README — 3.11).

## 11. Измеренные характеристики v0.1

Проверено в изолированном окружении (Python 3.12, OpenCV 5.1.0, FastAPI 0.168, без LaMa/ComfyUI; движок OpenCV, ComfyUI недоступен — 503 корректно):

| Операция | Условия | Результат |
|---|---|---|
| `POST /api/s` | PNG 1600×1067 | ~0.08 с |
| `POST .../compose` (preview) | 1600×1067 → 1400 px | 0.15–0.17 с |
| `pipeline.compose` preview | 4096×2731 → 1400 px | 0.14 с |
| `GET .../export` | 1600×1067 PNG | 0.24 с |
| `pipeline.compose` full | 4096×2731, все параметры | **2.9 с, пик RSS 1216 МБ** (до операции 96 МБ) |
| `POST .../inpaint` OpenCV | 1600×1067, маска ~2% кадра | 0.06–0.09 с |
| Инвариант вне маски (OpenCV) | `dilate=6` | 0 изменённых пикселей вне дилатированной маски |
| Дилатация маски против «провода» | зазор 4 px вокруг провода, `dilate=6` | 595 из 6000 пикселей провода попали в маску, 592 изменены после inpaint (при `dilate=0` — 0) |
| Персистентность | после очистки `SESSIONS` (имитация рестарта) | файл на диске есть, `GET /files/{sid}/source.png` → 404 |
| `inpaint-prompt` без ComfyUI | — | 503 с понятным сообщением |
| Path traversal / неизвестный файл | — | 404 |

Синтаксис: `python -m py_compile server/*.py` и `node --check web/app.js` — без ошибок.
Тестов в репозитории нет; скрипты проверки выполнялись вне проекта.

## 12. Оценка архитектуры (кратко)

**Сильные стороны**

- Прозрачная и компактная структура: три небольших серверных модуля с чистыми функциями, один фронтенд-файл; легко читать и переносить.
- Удачный для задачи набор технологий: OpenCV для гомографии и цветокоррекции, асинхронный httpx для ComfyUI, Canvas для ручной маски и draggable-углов, Docker + GPU-оверлей.
- Верные алгоритмические решения: разделение «инпейнтинг по маске» и «геометрический композитинг»; LAB-перенос цвета, перенос локального освещения, согласование масштаба параметров preview/export; детерминированное зерно; fallback LaMa → OpenCV; whitelist файлов и проверка sid.
- Хороший UX-каркас: live-предпросмотр, «до/после», киноплёнка состояний, горячие клавиши, адаптив, `prefers-reduced-motion`, понятные тосты и подтверждения.

**Ключевые ограничения (детали и рекомендации — в `docs/REVIEW.md`)**

- Метаданные сессий только в памяти; нет персистентности, списка сессий, TTL/очистки `temp/`.
- Нет очереди задач/прогресса/отмены: долгие HTTP-запросы, потеря работы при обрыве; гонки состояния на клиенте при сбросе сессии во время in-flight запросов.
- Композитинг в полном разрешении требует ~1.2 ГБ RSS на 4096×2731 и не ограничен по параллелизму.
- Качество «хирургии»: дилатация маски задевает провода; не реализована защитная маска для объектов поверх щита; статистика цвета берётся со старого щита (внутри quad).
- Режим ComfyUI: фиксированные имена загружаемых файлов, «первый попавшийся» чекпойнт, отсутствие специализированных inpaint-моделей, полная перегенерация без маски, отправка полноразмерного кадра без ресайза.
- Отсутствуют тесты, CI, зависимость-лок, конфигурация через модель настроек; контейнер работает от root; нет аутентификации и защиты от decompression bomb.
