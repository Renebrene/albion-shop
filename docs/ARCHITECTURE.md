# Архитектура проекта «Фотомонтаж» (`albion-shop`)

> Документ состоит из двух частей. **Раздел 0** описывает актуальную архитектуру
> после этапов 0–4 (M0–M4 «Точный монтаж»): модули, API v1, многоклиентность и
> конкурентность, фронтенд, автопоиск щита, деплой и метрики. **Разделы 1–12** —
> сохранённый разбор базовой версии **v0.1** («Щит·Студия») из экспорта чата
> `chat-export-1797806713754.json`; они оставлены как исторический контекст и
> ссылочная база для находок `F-xx` из [`docs/REVIEW.md`](REVIEW.md).

## 0. Актуальная архитектура M4 (после этапов 0–4)

> Раздел 0 обновлён по итогам этапов 0–4 (SQLite/задачи/TTL — M2, провайдеры
> инпейнтинга и ComfyUI v2 — M3, окклюзии/валидация/пресеты/UX, ES-модули + e2e
> и автопоиск щита YOLO-World ONNX — M4) и задач 5.3–5.4 этапа 5: бэкап/восстановление
> (`scripts/backup.py`, `scripts/restore.py`, `albion-shop-backup.timer`) и `/metrics`.

### 0.1. Компоненты и карта модулей

| Файл | Роль |
|---|---|
| `server/config.py` | `Settings` (pydantic-settings): все лимиты и параметры из окружения/`.env` — загрузки, пиксели, сторона кадра/preview, история, LaMa, JSON, семафоры, `STUDIO_DEFAULT_OWNER`, ComfyUI, автопоиск щита (`STUDIO_SHIELD_MODEL/ENGINE/CONF/CONCURRENCY`), docs, лог. Свойства `max_upload_bytes`, `max_json_bytes`. Экземпляр настроек создаётся в `create_app`, глобальных констант времени импорта нет |
| `server/sessions.py` | `Session(sid, owner, dir, quad, params, pinned, lock=RLock)` + `base_path()` (очищенный кадр, иначе исходник); `SessionStore`: восстановление сессий из SQLite и каталогов при старте (усыновление каталогов v0.1), `create(owner)`, `get(sid, owner)` (regex `sid` + проверка владельца → 404), `discard()`, `delete()`, `list(owner)`, `touch()`, `save_state()`, `set_pinned()` |
| `server/storage.py` | SQLite-хранилище метаданных: `sessions` (owner, title, quad/params/presets JSON, pinned, updated_at) и `jobs` (status, progress, stage, error, result). WAL, `PRAGMA user_version` (v2 — `presets`, миграция v1→v2 через `ALTER TABLE`), одно подключение под `RLock`, `mark_interrupted_jobs()` после рестарта, `job_counts()`/`session_count()` для `/metrics` |
| `server/jobs.py` | Фоновые задачи: `JobService.submit/cancel/stop`, `JobContext` (прогресс + флаг отмены), семафоры по видам (`inpaint`, `prompt`), статусы `queued/running/done/error/cancelled`, кооперативная отмена |
| `server/maintenance.py` | `StorageManager`: подсчёт занятого места, TTL черновиков/закреплённых, глобальная квота, очистка (не трогает занятые сессии с активными задачами) |
| `server/history.py` | История очистки: `history.json` + `history/step_XXXX.png`, `cleaned.png` как текущий шаг. `apply_image` (новый шаг, отбрасывание redo-ветки, trim по лимиту, синхронизация `cleaned.png`), `undo`, `redo`, `goto` (переход к любому шагу 0…N без удаления redo-ветки), `public_state`, `summary`, `load` (санитизация путей/битого JSON). `HistoryError` → 409 |
| `server/pipeline.py` | Чистые функции обработки: `save_upload`/`load_image_bgr`/`_prepare_image` (allowlist JPEG/MPO/PNG/WebP; MPO — многокадровый JPEG камер, берётся основной кадр; лимит пикселей до декодирования, EXIF-транспонирование, альфа на белом, `max_side`), `validate_quad` (4 точки, конечность, выпуклость, без самопересечений, clamp `[-1,2]`, площадь), `order_quad` (автоупорядочивание углов [TL,TR,BR,BL]), `decode_mask`/`dilate_mask`, `imwrite`/`imread` (атомарная запись tmp → replace, создание каталога), `inpaint` (OpenCV TELEA / LaMa с fallback и `note`), `composite_by_mask` (вне маски пиксели базы не меняются), `compose`/`compose_preview` (по умолчанию только яркость `color=0`; `stats=shield\|surround\|mix`; окклюдер исключается из статистики), `lama_status`/`cuda_ready` |
| `server/detect.py` | Автопоиск щита (4.3): `detect_ml` — YOLO-World v2 ONNX через `cv2.dnn` (letterbox 640×640, `letterbox` + `blobFromImage`, разбор `(4+C,N)`, NMS), `select_candidates` (до 3 кандидатов, вложенные исключаются), `refine_quad` (LSD-стороны bbox → перспективный четырёхугольник, sanity-check/fallback на bbox), `detect_classic` (контурный fallback для чистых сцен/синтетики), `status()` для `/caps`, `detect_shield()` (auto/ml/classic, `DetectorError` → 503); кэш `cv2.Net` и `_infer_lock` (инференс сериализуется) |
| `server/providers.py` | Реестр движков удаления: `InpaintProvider` (Protocol), `OpenCVProvider`, `LamaProvider`, `get(name)` с безопасным fallback, `engines()` для `/caps` |
| `server/workflows.py` | Реестр воркфлоу-шаблонов ComfyUI из `server/workflows/*.json`: `resolution` (прескейл), `grow_mask_by`, `sampler`, `scheduler`, `cfg`, `denoise_default`, `checkpoint` (рекомендуемые веса), `inpaint_model` (граф с `InpaintModelConditioning` для inpaint-чекпоинтов); `load_registry`, `get` с fallback на `default`, `describe` для `/caps` |
| `server/comfy.py` | `ComfyUI`: `alive(force)` с кэшем 10 с, `pick_model()` (явная настройка → рекомендованный шаблоном → кэш → первый чекпойнт ComfyUI), `generate()` под `asyncio.Semaphore`, уникальные UUID-имена входов `shield_src_<token>.png`/`shield_mask_<token>.png` и префикс выхода `shield_studio_<token>`, `overwrite=false`, сборка workflow (`VAEEncodeForInpaint` или `InpaintModelConditioning` при `inpaint_model`), прескейл под `resolution`, опрос `/history/{pid}` с настраиваемым `POLL_INTERVAL`, таймаут, ошибки `RuntimeError`/`TimeoutError`, очистка истории/выходов |
| `server/metrics.py` | Лёгкий реестр метрик Prometheus (без внешних зависимостей): counters (`studio_http_requests_total` по `method/route/status`, `studio_http_errors_total` по `status`), гистограмма `studio_http_request_duration_seconds` (бакеты 5 мс…60 с), in-flight gauge, `escape_label`, `gauge`/`gauge_family`, экспозиция text 0.0.4, сортировка серий, `Metrics` на приложение |
| `server/main.py` | `create_app(settings)` + `AppServices(settings, store, storage, maint, jobs, comfy, compose_sem, inpaint_sem, detect_sem)` и `metrics`; Pydantic-схемы (`ComposeBody`, `ExportBody`, `PromptBody`, `InpaintBody`, `PinBody`); роутеры API (`/api/v1` и временный алиас `/api`), файловый whitelist `/files/{sid}/{name}`, JSON-404 для неизвестных `/api/...`, `/healthz`, `/readyz`, `/caps` (включая `shield`), **`/metrics`** (gauges: сессии, размер/квота, задачи и очередь по видам, диск ФС, RSS, аптайм, LaMa, ComfyUI, GPU из `nvidia-smi` в threadpool; сам `/metrics` не учитывается), middleware лимита `Content-Length`, request-id/JSON-лога и HTTP-метрик с нормализацией маршрутов (`/api/v1/s/{sid}/...` → `/api/v1/s/{sid}/...`, `/files/{sid}/<static>`), обработчики 422/500, раздача `web/`; `lifespan` запускает фоновую очистку и сервис задач; `POST /s/{sid}/detect-shield` под `run_in_threadpool` и `detect_sem` |
| `web/js/*` | SPA без сборщика на нативных ES-модулях: `index.html`, `style.css`, `main.js` (точка входа), `state.js` (состояние, DOM-ссылки, дефолты), `geometry.js` (выпуклость/площадь/упорядочивание/point-in-poly), `api.js` (fetch/XHR/тосты/подтверждение/скачивание), `canvas.js` (три слоя, маски, UI-отрисовка по требованию), `ui.js` (виды/режимы/гейты/busy/углы), `compose.js` (live-композит, экспорт, параметры, пресеты, quad, сравнение), `jobs.js` (опрос задач, отмена, восстановление), `history.js` (инпейнт, undo/redo/goto, таймлайн), `input.js` (кисть/углы/горячие клавиши), `session.js` (загрузки, сброс, восстановление, caps), `onboard.js` (онбординг); self-hosted шрифты `web/fonts/` |
| `tests/*` | `test_pipeline.py`, `test_history.py`, `test_comfy.py` (fake HTTP-сервер ComfyUI), `test_api_smoke.py` (сквозные сценарии, конкурентность, MPO-загрузка), `test_stage2.py` (рестарт, владельцы, задачи, TTL/квоты, `/readyz`), `test_stage3.py` (защитная маска, провайдеры), `test_stage4.py` (окклюдер, геометрия, статистика, пресеты, goto), `test_detect.py` (автопоиск 4.3: ONNX/classic/refine/API/503), `test_models_check.py`, `test_download_models.py`, `conftest.py` (в тестах модель детектора отсутствует → classic); `tests/e2e/editor.e2e.mjs` — Playwright-сценарий UI (53 проверки, включая автопоиск) |
| `scripts/` | `bench_compose.py` — бенчмарк `pipeline.compose` 4096×2731 (время/пик RSS); `check_models.py` — качество удаления на GPU/ComfyUI; `download_models.py` — веса LaMa; `export_detector.py` — экспорт YOLO-World v2 в ONNX; `eval_detector.py` — метрики/скорость детектора на val/каталоге; `bench_lama_crops.py` — время LaMa на GT-кропах щитов; `backup.py` — online-снимок SQLite (`sqlite3.backup`) + сессии (без `exports/`, `*.tmp`, скрытых, `-wal/-shm`) → `manifest.json` (размеры/sha256) → `studio-backup-<UTC>.tar.gz` (атомарно `.partial` → rename), ротация `STUDIO_BACKUP_KEEP`; `restore.py` — проверка (`--verify-only`: gzip/tar, точный состав, путь без `..`/абсолюта/ссылок, размеры/sha256, `PRAGMA integrity_check`, таблицы `sessions`/`jobs`) и восстановление в пустой каталог (непустой — только `--force` с сохранением `.bak-<UTC>`) |
| `pyproject.toml`, `Makefile`, `package.json`, `eslint.config.mjs` | ruff, mypy (+`pydantic.mypy`), pytest/coverage, ESLint 9 + `globals`; команды `install/run/test/lint/fmt/bench/up/down` |
| `ci/github-actions-ci.yml` | CI-воркфлоу (перенести в `.github/workflows/ci.yml` после выдачи токену scope `workflow`): backend (ruff check/format, mypy, pytest --cov, bench), frontend (node --check, ESLint), e2e (Playwright + системный Chrome), docker build + smoke `/healthz` |
| `Dockerfile`, `docker-compose*.yml`, `.dockerignore`, `.env.example` | Контейнер `python:3.12-slim-bookworm`, non-root `app`, healthcheck, named volumes, CPU/GPU-профили; `STUDIO_BACKUP_DIR`/`STUDIO_BACKUP_KEEP` в `.env.example` |
| `deploy/` | `albion-shop.service` — systemd user-юнит сервера (8015); `albion-shop-backup.service`/`.timer` — ежедневный бэкап 03:30 (`Persistent=true`, случайный разброс); `prometheus-alerts.yml` — правила алертов (недоступность, 5xx > 5%, p95 > 2.5 с, диск > 80/90%, квота > 90%, очередь > 10, ComfyUI/GPU/VRAM) |

### 0.2. Поток запроса и состояние

```
Браузер (SPA, epoch + AbortController)
   │  /api/v1/...            /files/{sid}/{name}
   ▼
FastAPI (create_app)
   ├─ middleware Content-Length → 413 (лимиты upload/JSON)
   ├─ /api/v1/* (и алиас /api/*) → build_router(svc)
   │     caps, s, repl, detect-shield, inpaint, inpaint-prompt, compose, export,
   │     export-cleaned, history, undo-clean, redo-clean
   ├─ /files/{sid}/{name} → whitelist (source/cleaned/replacement/preview/mask)
   ├─ /api/{rest:path} → JSON-404; /healthz → {"ok": true}
   └─ / → StaticFiles(web/, html=True)
   │
   ├─ SessionStore: temp/<sid>/ + Session(owner, RLock, quad, params)
   ├─ pipeline.py: OpenCV/NumPy/Pillow, опц. LaMa (torch, lock модели)
   ├─ detect.py: YOLO-World ONNX через cv2.dnn (кэш Net, _infer_lock) / classic
   │     └─ импорт result ComfyUI через load_image_bgr → composite_by_mask
   └─ ComfyUI (httpx async): /system_stats, /upload/image, /prompt, /history, /view
```

Каталог сессии:

```
temp/<sid>/
├── source.png                 # нормализованный исходник (≤ STUDIO_MAX_SIDE)
├── replacement.png            # нормализованная замена
├── mask.png                   # последняя применённая маска (после дилатации)
├── cleaned.png                # текущий шаг очистки (отсутствует при index=0)
├── preview.jpg                # последний live-предпросмотр (≤ STUDIO_PREVIEW)
├── history.json               # {"version":1,"index":N,"entries":[...]} 
├── history/step_XXXX.png      # шаги очистки (≤ STUDIO_HISTORY_LIMIT)
└── exports/export_<uuid>.*    # временный файл экспорта, удаляется после отдачи
```

`cleaned.prev.png`/`cleaned.undo.png` из v0.1 больше не используются. Все записи
изображений/JSON атомарные (`.name.<uuid>.tmp` → `os.replace`), поэтому параллельные
читатели не видят недописанных файлов. `history.load` проверяет, что путь шага
остаётся внутри каталога сессии и лежит в `history/`.

### 0.3. API v1 и поведение

| Метод и путь | Режим | Вход → выход / эффект |
|---|---|---|
| `GET /healthz` | async | `{"ok": true}` |
| `GET /api/v1/caps?force=0` | async | `{lama, lama_installed, lama_weights, cuda, comfyui, comfyui_model, comfyui_url, workflow, workflows, engines, shield}`; `shield` = `{engine, active: ml-onnx\|classic\|null, ml, classic, model, conf, classes}`; опрос ComfyUI с кэшем |
| `POST /api/v1/s` | sync | multipart `file` (JPEG/MPO/PNG/WebP) → `save_upload` → `source.png`; возвращает `{sid,width,height,dir,url}`; при ошибке каталог удаляется (`discard`) |
| `POST /api/v1/s/{sid}/repl` | sync | multipart `file` → `replacement.png` под `s.lock`; `{width,height,url}` |
| `POST /api/v1/s/{sid}/detect-shield` | async (threadpool) | автопоиск щита по базе сессии (`s.base_path()`) без тела; `detect.detect_shield` под `svc.detect_sem` (внутри `_infer_lock`); ответ `{found, quad, score, label, candidates:[{quad,score,label}], engine: ml-onnx\|classic, ms, note}`; `engine=ml` без модели → 503; `auto` без модели → classic с `note`; координаты `quad` нормализованы [0..1] [TL,TR,BR,BL] |
| `POST /api/v1/s/{sid}/inpaint` | sync | JSON `{mask, protect?, engine: opencv\|lama, dilate 0…40}` (protect — защитная маска: её пиксели вычитаются из удаляемой); проверка непустой маски (422), `inpaint` под `s.inpaint_sem` и `s.lock`; пишет `mask.png`, шаг истории; ответ `{url,ms,engine,note,index,total,can_undo,can_redo}` |
| `POST /api/v1/s/{sid}/inpaint-prompt` | async | JSON `{prompt, mask?, protect?, dilate, steps 4…60, denoise 0.3…1, seed}`; проверка ComfyUI (`503`), захват `s.lock` без блокировки loop (`_acquire_async`), подготовка/коммит в threadpool, `comfy.generate` с `COMFYUI_TIMEOUT`; `TimeoutError→504`, ошибки ComfyUI/битое изображение→`502`, HTTPException пробрасывается; ответ `{url,ms,width,height,engine:"comfyui",note:null,index,total,can_undo,can_redo}` |
| `POST /api/v1/s/{sid}/compose` | sync | JSON `{quad, params, occluder?}` (Pydantic валидирует числа/диапазоны, `validate_quad`); `params` по умолчанию — только яркость (`color: 0`), `stats: shield\|surround\|mix`; 409 без replacement; сохраняет последние `quad/params` в сессию, рендерит `preview.jpg` под `s.compose_sem`; `{url, ms}` |
| `POST /api/v1/s/{sid}/export` | sync | JSON `{quad, params, occluder?, fmt: png\|jpeg, base: current\|source\|cleaned}`; **stateless**: использует `quad/params/base` из тела, а не сохранённые; `cleaned` без очистки → 409; рендер `scale=1.0` под `s.compose_sem`; `FileResponse` `shield_<sid>.<ext>` + `X-Render-Ms`, временный файл удаляется `BackgroundTask(path.unlink)` |
| `GET /api/v1/s/{sid}/export-cleaned` | sync | `cleaned.png` (409 если очистки нет) как `cleaned_<sid>.png` |
| `GET /api/v1/s/{sid}/history` | sync | `history.public_state` под `s.lock`: `{index,total,can_undo,can_redo,entries:[{id,engine,note,ms,created_at,active}]}` |
| `POST /api/v1/s/{sid}/undo-clean`, `/redo-clean`, `/history/goto {index}` | sync | `history.undo/redo/goto` под `s.lock`; на дне/вершине/вне диапазона → 409; возвращает `{index,total,can_undo,can_redo,entries,cleaned,url}` (`url: null` при `index=0`, `cleaned=false`) |
| `GET/POST /api/v1/s/{sid}/presets`, `DELETE .../presets/{name}` | sync | пресеты параметров композита в сессии (лимит 20, имя 1…40 без `/\\`); `{presets: {name: params}}`; чужая сессия → 404 |
| `GET /files/{sid}/{name}` | sync | `name ∈ {source.png, cleaned.png, replacement.png, preview.jpg, mask.png}` и файл существует, иначе 404; `Cache-Control: no-store` |
| `GET /api/v1/sessions` | sync | список сессий владельца (`X-Owner` / `STUDIO_DEFAULT_OWNER`): файлы, quad, params, история |
| `GET /api/v1/s/{sid}` | sync | полное состояние одной сессии (для восстановления UI) |
| `POST /api/v1/s/{sid}/pin` | sync | `{pinned: bool}` — закрепление сессии (TTL закреплённых) |
| `DELETE /api/v1/s/{sid}` | sync | удалить сессию и её каталог; 409, если сессия занята операцией |
| `POST /api/v1/s/{sid}/jobs/inpaint` | async | 202 `{id, status: queued, …}` — фоновая очистка по маске |
| `POST /api/v1/s/{sid}/jobs/inpaint-prompt` | async | 202 — фоновая генерация ComfyUI |
| `GET /api/v1/s/{sid}/jobs` | sync | последние задачи сессии |
| `GET /api/v1/jobs/{job_id}` | sync | статус, прогресс, стадия, ошибка, результат |
| `POST /api/v1/jobs/{job_id}/cancel` | sync | кооперативная отмена (из очереди — сразу) |
| `GET /api/v1/jobs/{job_id}/events` | async | SSE: смена статуса до завершения задачи |
| `GET /api/v1/system/storage` | sync | занятое место, квота, распределение по владельцам и сессиям |
| `POST /api/v1/system/cleanup` | sync | TTL/квота-очистка по требованию |
| `GET /readyz` | async | готовность: БД, запись на диск, последний известный статус ComfyUI |

Старые пути v0.1 (`/api/s`, `/api/s/{sid}/...`) работают как временные алиасы, кроме
`/files`; `clean-reset`/`clean-undo` удалены, неизвестные `/api/...` отвечают JSON-404.
Коды ошибок: `413` — превышен размер файла/JSON (и по `Content-Length`, и при потоковом
чтении); `422` — невалидный файл/JSON/маска/quad/params (единый `{"detail": "..."}`
по-русски), а также пустая маска; `404` — неизвестная сессия/файл/задача (в том числе
чужая сессия — владелец проверяется на всех `/s/{sid}/*` и `/files/*`); `409` — нет
replacement/очистки/шага истории или сессия занята; `507` — исчерпана дисковая квота;
`502/503/504` — ошибки/недоступность/таймаут ComfyUI; `500` — только непредвиденные ошибки
(JSON-ответ и лог).

### 0.4. Многоклиентность и конкурентность

| Механизм | Реализация в M2 | Что добавляет этап 3+ |
|---|---|---|
| Владение | `owner` хранится в SQLite и в `Session`; `X-Owner`/`STUDIO_DEFAULT_OWNER` определяют владельца запроса; `store.get(sid, owner)` возвращает 404 на чужую сессию, `GET /sessions` показывает только свои | Полноценная аутентификация вместо заголовка (этап 5), `owner_id` пользователя |
| Изоляция | отдельный каталог и файлы на сессию; `sid` = временная метка + 8 hex, проверяется `SID_RE`; whitelist имён; каталоги создаются с `mkdir(exist_ok=False)`; несостоявшаяся загрузка удаляет каталог | TTL и дисковые квоты уже в M2 (`STUDIO_TTL_*`, `STUDIO_MAX_GB`), фоновый сборщик; этап 3 — защитные маски |
| Сериализация одной сессии | `Session.lock` (`threading.RLock`) для всех изменяющих операций; фоновые задачи того же вида дополнительно ограничены семафорами | JobService уже в M2; этап 3 добавляет провайдеров inpaint с теми же лимитами |
| Глобальные CPU/GPU-лимиты | `compose_sem`, `inpaint_sem`, `detect_sem`, `asyncio.Semaphore` в `JobService` (`inpaint`, `prompt`) и в `ComfyUI`; **единый GPU-слот** `JobService._gpu` (`STUDIO_GPU_CONCURRENCY`, по умолчанию 1) для LaMa и ComfyUI; LaMa под `_LAMA_LOCK`, ONNX-детектор под `_infer_lock`; блокирующая работа — в threadpool | Очередь задач с приоритетами/таймаутами, провайдеры inpaint (этап 3), метрики очереди (этап 5) |
| Уникальность входов/выходов ComfyUI | UUID-имена загружаемых файлов и префикс `SaveImage` на каждую генерацию + `overwrite=false`; общий `client_id`; результат по `prompt_id` | Реестр воркфлоу и отмена через `/interrupt` (этап 3; сейчас отмена кооперативная, чтобы не рвать общий слот) |
| Клиент | `epoch` + `AbortController`; compose коалесцируется; `localStorage` хранит `sid` и восстанавливает слоты/углы/слайдеры/историю/пресеты; задачи показывают стадию/прогресс/позицию в очереди и отменяются кнопкой; активная задача подхватывается после перезагрузки (`GET /s/{sid}/jobs` → опрос → применение) | Сделано в этапе 4; e2e Playwright в `tests/e2e/editor.e2e.mjs` |
| Тесты | `test_stage2.py`: рестарт, изоляция владельцев, TTL/квота, жизненный цикл задач, отмена, SSE, параллельные задачи, прерванные задачи, `/readyz`; `test_stage4.py`: окклюзии, геометрия, статистика, пресеты, goto; `test_detect.py`: автопоиск (ML/classic/refine); `test_pipeline.py`/`test_api_smoke.py`: MPO-загрузки | e2e Playwright (53 проверки, включая автопоиск); нагрузочный тест 5–10 пользователей (этап 5) |

Ограничения M4: один процесс (блокировки сессий в памяти), `X-Owner` пока не является
границей безопасности (это делает аутентификация этапа 5), нет распределённой
блокировки между процессами/воркерами — запускается один Uvicorn-воркер. SQLite
хранит метаданные, но не изображения; история очистки остаётся в каталоге сессии.
Восстановление активной задачи после перезагрузки страницы реализовано в M4
(`resumeActiveJob` в `web/js/jobs.js`).

### 0.5. Пайплайн композита и памяти

1. `compose` переводит `quad` в пиксели базы, проверяет площадь (`contourArea ≥ 25`).
2. ROI = bbox quad + отступ под растушёвку/освещение; за пределами ROI базовые пиксели
   не копируются и не обрабатываются (память/время зависят от площади щита, а не кадра).
3. Если `replacement` заметно больше целевого щита, он предварительно уменьшается
   (`INTER_AREA`) до ~2× размера щита — убирает алиасинг и ускоряет warp.
4. Перспективный warp (`getPerspectiveTransform`/`warpPerspective`) в ROI, маска quad
   (`fillPoly`). Цвет — перенос среднего/СКО в LAB внутри quad (Reinhard, коэффициент
   `k_color`). Свет — низкочастотное поле `L_base / GaussianBlur(L_base·m)/GaussianBlur(m)`
   (σ ≈ max(W,H)/45), которое считается на уменьшенной копии ROI (до 8×) и
   масштабируется обратно; это снизило полный композит с ~2,2 с до ~0,8 с.
5. Зерно (σ = `grain × clip(std(high-pass(base)[sel]),1.5,10)`, фиксированный seed 7),
   блюр (`blur × scale`), растушёвка внутрь (`GaussianBlur` маски × маска, `feather × scale`),
   `opacity`; смешивание `base·(1−α) + warped·α` только в ROI. `preview` вызывает тот же
   `compose` с `scale = preview_side / max(H,W) ≤ 1`; `export` — `scale=1.0`.
6. `inpaint` всегда накладывает результат движка на оригинал по маске
   (`composite_by_mask`, мягкая граница внутрь, вне маски — 0 изменённых пикселей);
   LaMa при больших кадрах работает на уменьшенной до `STUDIO_LAMA_SIDE` копии.

Замер `scripts/bench_compose.py` (локально, Python 3.12, OpenCV 5.0, без GPU):
4096×2731, все параметры по умолчанию — медиана **≈0,78 с**, preview 1400 px —
**≈84 мс**, пик RSS **≈435 МБ** (бюджет этапа 1: ≤2 с / ≤200 мс / ≤500 МБ).

### 0.6. Фронтенд (`web/js/*`, ES-модули)

- **Модули** (без сборщика, `<script type="module" src="js/main.js">`):
  `state.js` (S, IMG, V, CAPS, `els`, дефолты параметров, `PARAM_SPECS`, `clamp`, `loadImg`),
  `geometry.js` (чистые функции `quadConvex/quadArea2/quadFinite/quadValid/orderQuad/pointInPoly`),
  `api.js` (JSON-fetch с `AbortSignal`, `xhrUpload` с прогрессом, тосты, confirm, downloadBlob),
  `canvas.js` (три слоя, маски в нативном разрешении, UI-отрисовка по `requestUi()`),
  `ui.js` (виды/режимы/инструменты, `updateGates`, busy-оверлей и `setBusyProgress`, алерты геометрии),
  `compose.js` (live-предпросмотр, экспорт, параметры и их undo/redo, пресеты, quad, сравнение),
  `jobs.js` (опрос задач/прогресс/очередь, отмена, `resumeActiveJob`), `history.js`
  (инпейнт OpenCV/LaMa/ComfyUI, применение результата, undo/redo/goto, таймлайн),
  `input.js` (указатель: маска/углы/разделитель, горячие клавиши), `session.js`
  (загрузки/drag&drop/буфер, сброс, восстановление сессии и caps), `onboard.js`, `main.js`.
- **Состояние `S`**: `sid`, `epoch`, `hist {index,total,canUndo,canRedo,entries}`, `busy`,
  `strokes/protectStrokes/occluderStrokes/redoStrokes`, `quad`, `params` (по умолчанию
  только яркость: `color:0`, `stats:'shield'`), `presets`, `paramUndo/paramRedo`,
  `quadAuto/quadCands/quadCandIdx/detectBusy`, `view` (`source|cleaned|replacement|result`), `hasRepl`, `cleaned`, `hasResult`,
  `compare`, `compareBase` (`source|cleaned`), `comparePos`, `activeCorner`, `quadError`.
- **Гонки и сеть:** `api()` бросает `Error.status` (422 от compose → алерт геометрии),
  `inflight`/`abortInflight()` отменяют устаревшее при сбросе; все продолжения проверяют
  `epoch`/`sid`; `scheduleCompose()` коалесцирует live-предпросмотр (один активный + хвост),
  ответ с ошибкой конкретного угла не сбрасывает свежий `quadError`.
- **Отрисовка:** `drawUi()` вызывается только по `requestUi()` (один rAF на изменения),
  «марширующий» пунктир — только в режиме `shield` с включёнными направляющими; в простое
  rAF-цикла нет.
- **Таймлайн и история очистки:** `renderTimeline()` строит шаг 0 «Исходник» и шаги 1…N
  из `history.public_state.entries` (движок, время, активный/пройденный/будущий);
  `goToHistory(index)` → `POST .../history/goto`, обновляет слот cleaned и вид без удаления
  redo-ветки. `cleanStep('undo'|'redo')` — кнопки Undo/Redo очистки; штрихи маски —
  `Ctrl+Z`/`Ctrl+Y`/`Ctrl+Shift+Z`.
- **Параметры и пресеты:** слайдеры (`PARAM_SPECS`) + `statsSel` (`shield|surround|mix`);
  история параметров с коалесцированием 600 мс (`Ctrl+Alt+Z`/`Ctrl+Alt+Shift+Z`/`Ctrl+Alt+Y`,
  кнопки, сброс к `PARAM_DEFAULTS`); пресеты в сессии (`renderPresets`, сохранить/применить/
  удалить, имя 1…40 символов); `stats` меняется без сброса остальных параметров.
- **Сравнение «до/после»:** на `result` — шторка с перетаскиванием; левая часть — `IMG.source`
  или `IMG.cleaned` по `compareBaseSel` (`cleaned` disabled, если очистки нет); подписи
  «ДО · ИСХОДНИК/ОЧИЩЕНО» и «ПОСЛЕ»; при смене базы перерисовывается `drawBase()`.
- **Геометрия и клавиатура:** `orderQuad`/`quadValid` на клиенте; перетаскивание угла/всего
  quad с подсветкой проблемного угла и `quadAlert`; `1`–`4` — активный угол, стрелки ±1 px
  (`Shift` ±10 px), `Tab`/`Shift+Tab` — цикл углов 1→4, `B`/`E`/`P`/`O` — инструменты,
  `[`/`]` — размер кисти. `initQuad()` сбрасывает углы по центру, `btnQuadOrder` —
  упорядочивание TL→TR→BR→BL.
- **Автопоиск щита (4.3):** кнопка `#btnQuadAuto` «Найти щит» доступна после загрузки
  исходника в режиме `shield`; `POST .../detect-shield` → `applyAutoCandidate` ставит
  найденный `quad` (при >=2 кандидатах повторное нажатие перебирает их по кругу),
  `S.quadAuto` сохраняет автоквад при загрузке замены (`session.js`), `updateGates`
  блокирует кнопку на `detectBusy`, подпись/подсказка зависит от `caps.shield.active`
  (`ml-onnx` или `classic`). Найденный quad затем свободно доводится мышью/клавиатурой.
- **BUSY/очередь/восстановление:** `pollJob()` показывает стадию, процент или
  indeterminate-полосу «в очереди: ждёт слот · позиция N»; `resumeActiveJob()` после
  перезагрузки находит queued/running задачу (`GET /s/{sid}/jobs`) и применяет результат.
  `restoreSession()` восстанавливает слоты, quad, params, presets, history и view.
- **Онбординг/доступность:** панель `#onboard` при первом заходе (`localStorage['studio.onboard']`),
  кнопка «?» открывает повторно; `aria-label`, `aria-expanded`, `aria-current`, фокус-ловушка
  и возврат фокуса в confirm; `prefers-reduced-motion`; все внешние строки — только `textContent`
  (без `innerHTML`); шрифты локальные (`fonts.css`, `web/fonts/`).
- **E2E:** `tests/e2e/editor.e2e.mjs` (playwright-core) сам поднимает временный FastAPI
  (OpenCV, без ComfyUI; `STUDIO_SHIELD_MODEL` указывает на несуществующий файл ради
  детерминированного classic-детектора) и проверяет полный сценарий монтажёра (53 проверки,
  включая автопоиск синтетического щита), скачивание экспорта, восстановление сессии и
  отсутствие ошибок консоли; `npm run e2e`, `make e2e`.

### 0.7. Развёртывание и эксплуатация

- `Dockerfile`: `python:3.12-slim-bookworm`, зависимости из `server/requirements.txt`
  (точные пины), опционально `requirements-gpu.txt` при `INSTALL_LAMA=1`, копирование
  `server/` и `web/`, каталоги `/app/temp` и `/app/.cache` принадлежат пользователю
  `app` (`uid/gid 10001`), `USER app`, `HEALTHCHECK` на `/healthz`.
- `docker-compose.yml`: сборка CPU-профиля, порт `${STUDIO_BIND:-127.0.0.1}:8000:8000`,
  named volume `studio-temp:/app/temp` (каталоги сессий **и** SQLite `studio.db`),
  `COMFYUI_URL` по умолчанию `http://host.docker.internal:8188`,
  `extra_hosts: host-gateway`, healthcheck.
- Очистка: TTL и квота настраиваются (`STUDIO_TTL_DRAFTS_DAYS`, `STUDIO_TTL_PINNED_DAYS`,
  `STUDIO_MAX_GB`); фоновая задача работает при старте и раз в час, вручную —
  `POST /api/v1/system/cleanup`, отчёт — `GET /api/v1/system/storage`.
- `docker-compose.gpu.yml`: `INSTALL_LAMA=1`, reservation NVIDIA GPU, volume
  `lama-cache:/app/.cache` (кэш torch/весов LaMa).
- Настройки — `.env` / переменные окружения (`.env.example`), см. также
  [`docs/DEPLOYMENT.md`](DEPLOYMENT.md). Публикация в интернет запрещена до этапа 5
  (нет аутентификации); для LAN — reverse proxy с TLS/auth или `STUDIO_BIND=0.0.0.0`
  в доверенной сети.
- Локальный рабочий сервер на хосте: systemd user-юнит `albion-shop.service`
  (`deploy/albion-shop.service`), `WorkingDirectory=/home/alexice/projects/albion-shop`,
  `ExecStart=.venv/bin/python -m uvicorn server.main:app --host 0.0.0.0 --port 8015`,
  `Restart=always`, `WantedBy=default.target`, linger включён — сервис поднимается
  при старте системы. `.env` задаёт `STUDIO_TEMP`, квоты, `STUDIO_SHIELD_*` и ComfyUI;
  ONNX-модель лежит в `models/` (gitignored). GPU-профиль LaMa установлен в `.venv`
  (torch 2.13.0+cu130, `simple-lama-inpainting`), `/caps` отдаёт `lama:true`, `cuda:true`,
  `shield.active:"ml-onnx"`. Подробности — `docs/DEPLOYMENT.md` §8.
- Наблюдаемость (5.4): `GET /metrics` (Prometheus text 0.0.4) на том же порту;
  приложение отдаёт HTTP-метрики, очередь/сессии/диск/RSS/аптайм и GPU через
  `nvidia-smi` (без импорта torch/CUDA-контекста); правила алертов —
  `deploy/prometheus-alerts.yml`; дашборд-запросы и scrape-конфиг — `RUNBOOK.md` §4.
- Бэкап (5.3): таймер `albion-shop-backup.timer` (03:30) → `scripts/backup.py` →
  `/media/alexice/TEST/albion-shop-backups/studio-backup-*.tar.gz` (14 последних,
  `STUDIO_BACKUP_KEEP`), проверка/восстановление — `scripts/restore.py`; в
  `~/.config/systemd/user/` соседствуют чужие `albion-backup.*` (`albion-files`) —
  имена наших юнитов только `albion-shop*`. Процедуры и учения — `RUNBOOK.md` §5.

### 0.8. Качество и проверки

- 131 pytest-тест (`pytest --cov=server`); тесты покрывают
  пайплайн, историю (undo/redo/goto), ComfyUI-адаптер (fake HTTP-сервер), API-валидацию,
  лимиты 413/422, path traversal, fallback LaMa, провайдеры инпейнтинга, окклюзии,
  валидацию/упорядочивание quad, статистику (`shield|surround|mix`), пресеты, конкурентность
  и изоляцию сессий, рестарт с SQLite, изоляцию владельцев, задачи/отмену/SSE, TTL и квоты,
  `/readyz`, автопоиск щита (ML/classic/refine/API/503), MPO-загрузки, а также этап 5
  (`tests/test_stage5.py`: `/metrics` с лейблами/очередью/нормализацией путей,
  roundtrip бэкап→проверка→восстановление, ротация, отказ на непустую цель/`--force`,
  порча/подмена/`../`/битая БД, CLI `backup.py`/`restore.py`).
- E2E: `tests/e2e/editor.e2e.mjs` (Playwright/headless Chrome) — **53 проверки** полного
  сценария UI (включая автопоиск); зелёный локально и в CI-шаблоне.
- `ruff check`, `ruff format --check`, `mypy server` (с плагином `pydantic.mypy`),
  `npm run check` (`node --check web/js/*.js`), ESLint 9 — без ошибок.
- CI: `ci/github-actions-ci.yml` (backend + frontend + e2e + docker build/smoke);
  активируется переносом в `.github/workflows/ci.yml` токеном со scope `workflow`.
- Проверено на RTX 3060 12 ГБ (не в CI): ComfyUI 0.32 (SDXL, SDXL-Inpaint, MAT),
  LaMa на GPU, кадр 12 Мп через API; детектор щита — на 100 val-фото (`billboard_v1`)
  и 30 случайных фото `/media/alexice/TEST/новаябазафото`; LaMa на кропах щитов;
  методика, лицензии (YOLO-World — AGPL-3.0) и рекомендации — [`docs/MODELS.md`](MODELS.md).
  Не проверялись локально: сборка Docker-образа (нет Docker CLI) и FLUX.1 Fill
  (non-commercial, адаптер не поддерживает FLUX-граф).
- Осталось за рамками M4: реальная аутентификация (вместо `X-Owner`, этап 5),
  4.8 — пользовательские тесты на 10–15 реальных фото с монтажёрами.

---

### Приложение: разбор базовой версии v0.1

> Разделы ниже описывают исходный прототип v0.1 до этапов 0–1 и оставлены для
> контекста находок ревью. Актуальное устройство — в разделе 0.

## 1. Резюме (v0.1)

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
