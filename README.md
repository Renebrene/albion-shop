# Фотомонтаж — `albion-shop`

Веб-инструмент для фотомонтажа рекламных щитов:

1. **Удаление лишних объектов** (ветки, провода и т. п.) по маске — LaMa / OpenCV — или по текстовому промту через ComfyUI. Есть история очистки с Undo/Redo.
2. **Замена картинки на щите** — вставка нового изображения по 4 углам (гомография OpenCV) с живой подгонкой цвета, освещения, зерна и растушёвки. **Автопоиск щита** кнопкой «Найти щит» (YOLO-World ONNX на CPU + контурный fallback) с ручной доводкой углов.
3. **Сравнение «до/после» и экспорт** результата в полном разрешении (PNG/JPEG) по актуальной спецификации `{base, quad, params, fmt}`.

> **Статус:** завершены **этапы 0–3** (M0, M1 «Надёжный MVP», M2 «Работа не теряется»,
> M3 «Чистое удаление») и задачи **этапа 4** 4.1–4.7 (M4 «Точный монтаж», включая
> автопоиск щита 4.3 и e2e Playwright). Идёт **этап 5** (продакшен-эксплуатация):
> сделаны 5.3 (бэкап/восстановление, таймер systemd) и 5.4 (`/metrics` Prometheus,
> runbook). Осталось: 4.8 — пользовательские тесты на реальных фото (нужны
> монтажёры), 5.1–5.2 (аутентификация/периметр, контейнеры), 5.6 (нагрузка),
> 5.7 (пилот). Дорожная карта — [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md).
> Сервер на рабочей машине поднят как systemd user-сервис `albion-shop.service`
> на порту **8015**, ежедневный бэкап — `albion-shop-backup.timer` (см.
> [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) §8 и [`docs/RUNBOOK.md`](docs/RUNBOOK.md)).

## Документация проекта

| Документ | Что внутри |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Актуальная архитектура (модули, API v1, многоклиентность, конкурентность, фронтенд) + разбор базовой версии v0.1 |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Развёртывание: Docker CPU/GPU, настройки, LAN, обновление, локальный systemd-сервис (порт 8015), бэкапы, ограничения |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Эксплуатация: рестарт/логи, `/metrics` и алерты Prometheus, бэкап/восстановление (учения), инциденты |
| [`docs/MODELS.md`](docs/MODELS.md) | Движки удаления (OpenCV/LaMa/ComfyUI), автопоиск щита (YOLO-World ONNX vs photobase, LaMa на кропах), замеры на RTX 3060, лицензии весов |
| [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) | Пошаговый план до продакшена, статусы этапов 0–4, требования multi-client |
| [`docs/REVIEW.md`](docs/REVIEW.md) | Рекомендации и находки ревью v0.1 (F-01…F-22) с приоритетами |

## Возможности

- **Работа не теряется:** метаданные сессий и задач в SQLite (`STUDIO_TEMP/studio.db`), сессии восстанавливаются после рестарта сервера, `localStorage` возвращает последнюю сессию после перезагрузки страницы (слоты, углы, слайдеры, история).
- **Владельцы сессий:** у каждой сессии есть `owner` (пока `X-Owner`/`STUDIO_DEFAULT_OWNER`), чужая сессия/файл/задача отвечают 404; список `GET /api/v1/sessions` — только свои.
- **Задачи с прогрессом:** `POST .../jobs/inpaint` и `.../jobs/inpaint-prompt` → `202 {job_id}`, статус/прогресс/стадия, отмена, SSE-события; в UI — прогресс и кнопка «Отменить». Задачи переживают рестарт как «прервано» и не смешиваются между сессиями.
- **GPU-очередь:** LaMa и ComfyUI делят один GPU-слот (`STUDIO_GPU_CONCURRENCY`, по умолчанию 1). Если видеокарта занята, новая задача получает статус «в очереди: ждёт GPU» (и позицию в очереди) вместо параллельного запуска.
- **TTL и квоты:** `STUDIO_TTL_DRAFTS_DAYS`, `STUDIO_TTL_PINNED_DAYS`, `STUDIO_MAX_GB`, закрепление сессии; фоновая очистка при старте и раз в час, `GET /system/storage`, `POST /system/cleanup`; при переполнении загрузка получает 507.
- **Наблюдаемость:** JSON-логи с `request_id` (`X-Request-ID`), `owner`, `sid`, `job_id`, таймингами; `GET /readyz` (БД + диск + последний статус ComfyUI); `GET /metrics` в формате Prometheus (HTTP-запросы/ошибки/латентность по шаблонам маршрутов без `sid`, очередь задач, сессии, память, диск, GPU через `nvidia-smi` без инициализации CUDA); OpenAPI по `STUDIO_ENABLE_DOCS`.
- **Бэкап и восстановление (5.3):** `scripts/backup.py` снимает согласованный снимок SQLite (online backup API) и сессии в `studio-backup-<UTC>.tar.gz` с `manifest.json` (размеры и sha256), ротирует архивы (`STUDIO_BACKUP_KEEP`, по умолчанию 14) и пишется атомарно; `scripts/restore.py` проверяет sha256/размеры, `PRAGMA integrity_check`, запрещает path traversal/ссылки/лишние файлы, непустую цель меняет только с `--force` (старая сохраняется как `.bak-*`). На хосте работает ежедневный `albion-shop-backup.timer` (03:30, `Persistent=true`, архивы на внешнем диске). Проверка и восстановление — `docs/RUNBOOK.md`.
- **Безопасные загрузки:** JPG/MPO (многокадровый JPEG камер — берётся основной кадр), PNG, WebP; проверка лимита пикселей до декодирования, EXIF-ориентация, альфа на белом фоне, лимит размера по `Content-Length` и потоково (413), понятные 422 на битые файлы/JSON/маски/quad.
- **Автопоиск щита (4.3):** кнопка «Найти щит» (`POST /api/v1/s/{sid}/detect-shield`) — YOLO-World v2 в ONNX через `cv2.dnn` (CPU, без torch/ultralytics в рантайме) + уточнение четырёхугольника по LSD-сторонам + контурный `classic`-fallback; до 3 кандидатов с перебором повторным нажатием, ручная доводка углов, найденный quad не сбрасывается при загрузке замены. На 100 val-фото `billboard_v1`: 100/100 найдено, mean IoU 0.929, median 168.5 мс (CPU); на 30 случайных фото новой базы — 26/30. Веса ONNX (~47.8 МиБ, AGPL-3.0) в git не хранятся: `scripts/export_detector.py`; без модели — `classic`. Сравнение с `albion-photobase` и замеры LaMa на кропах — [`docs/MODELS.md`](docs/MODELS.md) §7.
- **Окклюзии поверх щита:** кисть «Оставить поверх» (`O`) на результате: провода/ветки перед щитом не закрашиваются новой рекламой (маска передаётся в compose/export как `occluder`).
- **Защитная маска:** третья кисть «Защитить» — пиксели под ней не меняются при удалении (и для OpenCV/LaMa, и для ComfyUI); маска растеризуется в нативном разрешении исходника.
- **История очистки:** шаги `history/step_XXXX.png` + `history.json`, Undo/Redo и переход к любому шагу таймлайна (`POST .../history/goto`); новый инпейнт после отмены отбрасывает redo-ветку; глубина ограничена `STUDIO_HISTORY_LIMIT`. Пресеты параметров композита сохраняются в сессии (`presets` в SQLite, миграция схемы v2).
- **Экспорт по спецификации:** `POST /api/v1/s/{sid}/export` принимает `{base, quad, params, fmt}` и не зависит от последнего сохранённого compose; файл удаляется после отдачи.
- **Клиент без гонок:** `epoch` + `AbortController`, коалесцирующий live-предпросмотр, dirty-флаг отрисовки, redo штрихов маски. После перезагрузки страницы восстанавливаются сессия, параметры, пресеты, история и активная фоновая задача (с индикацией очереди/стадии).
- **UX монтажёра:** таймлайн очистки с переходом к любому шагу, undo/redo параметров композита (`Ctrl+Alt+Z`/`Ctrl+Alt+Shift+Z`/`Ctrl+Alt+Y`), сравнение «до/после» с выбором базы (исходник/очищенное), пресеты параметров в сессии, управление углами с клавиатуры (`1`–`4`, стрелки, `Shift` — шаг 10 px, `Tab`/`Shift+Tab`), подсветка невалидной геометрии, прогресс стадий, онбординг по «?» и бренд «Фотомонтаж».
- **Память под контролем:** композит по ROI, поле освещения на уменьшенной копии; на 4096×2731 ~0,72 с и пик RSS ~437 МБ.
- **Многоклиентная основа:** изоляция каталогов, per-session `RLock`, семафоры на CPU-композит/inpaint/ComfyUI, задачи в очереди по видам, единый GPU-слот LaMa/ComfyUI.
- **Фронтенд без сборщика:** нативные ES-модули `web/js/*.js` с JSDoc, self-hosted шрифты, доступность (aria-label, фокус-ловушка, клавиатура), e2e Playwright.

## Структура репозитория

```
albion-shop/
├── server/
│   ├── config.py            # pydantic-settings: лимиты, конкурентность, TTL/квоты, ComfyUI
│   ├── storage.py           # SQLite: метаданные сессий и задач (jobs), WAL
│   ├── sessions.py          # Session (owner, RLock) и SessionStore (temp/<sid>, восстановление)
│   ├── jobs.py              # фоновые задачи: прогресс, отмена, семафоры по видам
│   ├── maintenance.py       # диск: учёт, TTL, квота, очистка
│   ├── logging_setup.py     # JSON-логи + контекст request_id/owner/sid/job_id
│   ├── metrics.py           # лёгкие Prometheus-метрики (counters/histogram/in-flight)
│   ├── history.py           # история очистки: apply/undo/redo, атомарные файлы
│   ├── pipeline.py          # загрузка/валидация (JPEG/MPO/PNG/WebP), inpaint (LaMa/OpenCV), compose
│   ├── detect.py            # автопоиск щита: YOLO-World ONNX (cv2.dnn), refine LSD, classic fallback
│   ├── providers.py         # реестр движков удаления (InpaintProvider: opencv/lama)
│   ├── workflows.py         # реестр воркфлоу-шаблонов ComfyUI (server/workflows/*.json)
│   ├── comfy.py             # HTTP-клиент ComfyUI (уникальные имена, семафор)
│   ├── main.py              # create_app(), API v1 + временные алиасы /api, статика
│   ├── requirements.txt     # runtime-пины (Python 3.12)
│   ├── requirements-dev.txt # + pytest/pytest-cov/ruff/mypy
│   └── requirements-gpu.txt # torch/torchvision/simple-lama-inpainting (INSTALL_LAMA=1)
├── web/
│   ├── index.html           # SPA-разметка (без сборщика)
│   ├── style.css            # тёмная тема «рекламный щит»
│   ├── js/                  # ES-модули: state, geometry, api, canvas, ui, compose,
│   │                        #   jobs, history, input, session, onboard, main
│   ├── fonts.css, fonts/    # self-hosted шрифты
├── tests/                   # pytest: pipeline, history, comfy, API smoke/конкурентность
│   └── e2e/editor.e2e.mjs   # Playwright e2e редактора (поднимает временный FastAPI)
├── scripts/bench_compose.py # бенчмарк 4096×2731: время и пик RSS
├── scripts/check_models.py  # проверка качества удаления на GPU/ComfyUI (этап 3.7)
├── scripts/download_models.py # загрузка весов LaMa (с докачкой)
├── scripts/export_detector.py # экспорт YOLO-World v2 → ONNX (в окружении с ultralytics)
├── scripts/eval_detector.py # метрики/скорость детектора щита на val/каталоге фото
├── scripts/bench_lama_crops.py # замер LaMa на GT-кропах щитов (CUDA/CPU)
├── scripts/backup.py        # бэкап SQLite (online snapshot)+сессий в tar.gz с манифестом/ротацией
├── scripts/restore.py       # проверка и восстановление архива (integrity_check, sha256, --force)
├── deploy/albion-shop.service       # systemd user-юнит локального сервера (порт 8015)
├── deploy/albion-shop-backup.service/.timer # ежедневный бэкап (03:30, systemd user timer)
├── models/                  # ONNX-веса детектора (gitignored; ~47.8 МиБ)
├── docs/                    # архитектура, деплой, план, ревью, модели (MODELS.md)
├── pyproject.toml           # ruff, mypy, pytest, coverage
├── Makefile                 # install/run/test/lint/fmt/bench/up/down
├── package.json, eslint.config.mjs, package-lock.json
├── ci/github-actions-ci.yml # CI (перенести в .github/workflows/ci.yml): ruff, mypy, pytest, eslint, docker build
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── docker-compose.gpu.yml
└── README.md
```

## Быстрый старт (нативно, Python 3.12+)

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r server/requirements-dev.txt
npm ci                       # ESLint, playwright-core (e2e) — нужен Node 20+
cp .env.example .env         # при необходимости поправьте настройки
make run                     # uvicorn на 127.0.0.1:8000
# → http://127.0.0.1:8000
```

Без `make`:

```bash
uvicorn server.main:app --host 127.0.0.1 --port 8000
```

Для GPU-инпейнтинга LaMa дополнительно установите `server/requirements-gpu.txt`
(или соберите GPU-образ, см. ниже) и скачайте веса:
`python scripts/download_models.py` (с докачкой, ~200 МБ). Без LaMa автоматически
используется OpenCV.

Для автопоиска щита нужна ONNX-модель (в git не входит). Экспорт в окружении с
`ultralytics` (например, из соседнего проекта `albion-photobase`):

```bash
/home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py \
  --weights /home/alexice/projects/albion-photobase/data/models/yolov8s-worldv2.pt
# → models/billboard-yolov8s-worldv2.onnx (~47.8 МиБ, AGPL-3.0)
```

После этого `.env` с `STUDIO_SHIELD_MODEL=models/billboard-yolov8s-worldv2.onnx`
(и `STUDIO_SHIELD_ENGINE=auto`) даёт активный `ml-onnx` в `/api/v1/caps`; без
файла сервер автоматически использует контурный `classic`-детектор. Модель
YOLO-World v2 распространяется по AGPL-3.0 (см. `docs/MODELS.md` §7).

## Docker

```bash
docker compose up -d --build                                              # CPU (OpenCV), 127.0.0.1:8000
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build   # + LaMa на GPU
docker compose ps                                                         # STATUS: healthy
```

Подробности (порт только на localhost, доступ из LAN через reverse proxy, volume
сессий и кэша весов, обновление) — в [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Проверки и бенчмарк

```bash
make test        # pytest с покрытием (131 тест)
make lint        # ruff check + format --check, mypy server, node --check, ESLint
make e2e         # Playwright e2e: временный FastAPI (OpenCV/classic-детектор) + headless Chrome
make fmt         # автоисправление ruff
make bench       # scripts/bench_compose.py — время и пик RSS
```

E2E сам поднимает временный сервер (OpenCV-инпейнт, без ComfyUI/GPU; детектор
щита принудительно `classic` без загрузки 50 МБ ONNX) и проходит сценарий
«загрузка → маска/защита → инпейнт → замена → углы/клавиатура → параметры
и пресеты → сравнение → экспорт → восстановление сессии → новая сессия →
автопоиск щита» (53 проверки). Нужен Python с `server/requirements-dev.txt`
(можно задать `PYTHON=/путь/к/python`) и Chrome/Chromium (или
`E2E_CHROME=/путь/к/chrome`); для проверки уже запущенного сервера —
`E2E_BASE_URL=http://127.0.0.1:8015 npm run e2e`.

Готовый CI-воркфлоу лежит в `ci/github-actions-ci.yml` (ruff, mypy, pytest,
ESLint, e2e, сборка Docker-образа со smoke-проверкой `/healthz`). GitHub принимает
файлы `.github/workflows/*` только от токенов со scope `workflow`, поэтому
воркфлоу пока не активирован: после выдачи токену этого scope перенесите файл
в `.github/workflows/ci.yml` и запушьте.

## API (кратко)

Канонические пути — `/api/v1/...`; на время этапа 2 сохранены алиасы `/api/...`
(кроме `/files`). Подробности и коды ошибок — в `docs/ARCHITECTURE.md`.

| Метод и путь | Назначение |
|---|---|
| `GET /healthz` | liveness: `{"ok": true}` |
| `GET /readyz` | готовность: БД, запись на диск, последний статус ComfyUI |
| `GET /metrics` | Prometheus text 0.0.4: HTTP-счётчики/латентность/ошибки, очередь задач, сессии, память, диск, GPU |
| `GET /api/v1/caps?force=0` | возможности: LaMa (пакет/веса), CUDA, ComfyUI, модель, `shield` (ML/classic) |
| `POST /api/v1/s` | создать сессию (multipart `file`: JPEG/MPO/PNG/WebP → `source.png`) |
| `GET /api/v1/sessions` | список своих сессий (файлы, quad, params, история) |
| `GET /api/v1/s/{sid}` | полное состояние сессии (восстановление UI) |
| `POST /api/v1/s/{sid}/repl` | загрузить замену (`replacement.png`) |
| `POST /api/v1/s/{sid}/detect-shield` | автопоиск щита → `{found, quad, score, label, candidates, engine, ms, note}` |
| `POST /api/v1/s/{sid}/inpaint` | удаление по маске `{mask, engine, dilate}` (синхронно) |
| `POST /api/v1/s/{sid}/inpaint-prompt` | генерация ComfyUI `{prompt, mask?, steps, denoise, seed, dilate}` (синхронно) |
| `POST /api/v1/s/{sid}/jobs/inpaint`, `.../jobs/inpaint-prompt` | те же операции как фоновые задачи: `202 {job_id}` |
| `GET /api/v1/jobs/{id}`, `POST .../cancel`, `GET .../events` | статус/прогресс, отмена, SSE |
| `POST /api/v1/s/{sid}/compose` | live-предпросмотр `{quad, params, occluder?}` → `preview.jpg`; `params.stats` — `shield` / `surround` / `mix`, по умолчанию только яркость (`color: 0`) |
| `POST /api/v1/s/{sid}/export` | экспорт `{quad, params, fmt, base}` → PNG/JPEG (stateless) |
| `GET /api/v1/s/{sid}/export-cleaned` | скачать текущий `cleaned.png` |
| `GET /api/v1/s/{sid}/history` | состояние истории очистки (шаги, активный индекс) |
| `POST /api/v1/s/{sid}/undo-clean`, `/redo-clean`, `/history/goto {index}` | отменить/повторить шаг или перейти к любому шагу таймлайна |
| `GET/POST /api/v1/s/{sid}/presets`, `DELETE .../presets/{name}` | пресеты параметров композита, сохраняются в сессии (до 20) |
| `POST /api/v1/s/{sid}/pin` | закрепить сессию (не удаляется по TTL черновиков) |
| `DELETE /api/v1/s/{sid}` | удалить сессию |
| `GET /api/v1/system/storage`, `POST /system/cleanup` | занятое место/квота и ручная очистка |
| `GET /files/{sid}/{name}` | только whitelist: `source.png`, `cleaned.png`, `replacement.png`, `preview.jpg`, `mask.png`, `occluder.png` |

## Переменные окружения

Полный список с комментариями — в [`.env.example`](.env.example); чтение —
`server/config.py`. Основные:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `STUDIO_TEMP` | `./temp` | корень сессий и SQLite (в контейнере `/app/temp`) |
| `STUDIO_DB` | пусто → `$STUDIO_TEMP/studio.db` | путь к SQLite с сессиями и задачами |
| `STUDIO_TTL_DRAFTS_DAYS` | `7` | TTL черновиков, дни (0 — отключить) |
| `STUDIO_TTL_PINNED_DAYS` | `30` | TTL закреплённых сессий, дни |
| `STUDIO_MAX_GB` | `10` | квота каталога сессий, ГБ (0 — без квоты) |
| `STUDIO_MAX_UPLOAD_MB` | `40` | лимит файла загрузки, МБ (1…512) |
| `STUDIO_MAX_PIXELS` | `60000000` | лимит пикселей исходника/замены до декодирования |
| `STUDIO_MAX_SIDE` | `4096` | максимальная сторона после нормализации |
| `STUDIO_PREVIEW` | `1400` | сторона живого предпросмотра, px |
| `STUDIO_HISTORY_LIMIT` | `10` | глубина истории очистки (1…50) |
| `STUDIO_LAMA_SIDE` | `2048` | рабочая сторона кадра для LaMa |
| `STUDIO_MAX_JSON_MB` | `16` | лимит JSON-тела с масками |
| `STUDIO_COMPOSE_CONCURRENCY` | `2` | одновременных CPU-композитов |
| `STUDIO_INPAINT_CONCURRENCY` | `2` | одновременных операций удаления |
| `STUDIO_COMFY_CONCURRENCY` | `1` | одновременных генераций ComfyUI |
| `STUDIO_GPU_CONCURRENCY` | `1` | единый GPU-слот для LaMa и ComfyUI; остальные задачи ждут в очереди |
| `STUDIO_SHIELD_MODEL` | `models/billboard-yolov8s-worldv2.onnx` | путь к ONNX-модели детектора (относительно корня проекта) |
| `STUDIO_SHIELD_ENGINE` | `auto` | `auto` (ML при наличии файла, иначе classic) / `ml` (503 без модели) / `classic` |
| `STUDIO_SHIELD_CONF` | `0.4` | порог уверенности YOLO-World (0.05…0.95) |
| `STUDIO_SHIELD_CONCURRENCY` | `2` | одновременных HTTP-запросов автопоиска (ONNX-инференс сериализуется) |
| `STUDIO_DEFAULT_OWNER` | `local` | владелец сессий до появления аутентификации |
| `STUDIO_BACKUP_DIR` | `./backups` | каталог архивов `studio-backup-*.tar.gz` (вне `STUDIO_TEMP`; на хосте — внешний диск) |
| `STUDIO_BACKUP_KEEP` | `14` | сколько последних архивов хранить при ротации (1…365) |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | адрес ComfyUI |
| `COMFYUI_CHECKPOINT` | пусто (рекомендованный шаблоном или первый) | явное имя модели ComfyUI |
| `COMFYUI_WORKFLOW` | `default` | шаблон воркфлоу (`default`, `sdxl-inpaint`; FLUX не поддерживается — см. `docs/MODELS.md`) |
| `COMFYUI_NEGATIVE` | `blurry, low quality…` | негативный промт |
| `COMFYUI_TIMEOUT` | `240` | таймаут генерации, с |
| `STUDIO_ENABLE_DOCS` | `false` | включить `/docs` и OpenAPI |
| `STUDIO_LOG_LEVEL` | `INFO` | уровень логов |

## Многоклиентность (заложено в M1)

Сервер рассчитан на одновременную работу нескольких клиентов в одном процессе:

- **Изоляция:** каждая сессия — отдельный каталог `temp/<sid>/` с собственными файлами и историей; доступ к `/files` — только по валидированному `sid` и whitelist имён; сессии имеют поле `owner`.
- **Сериализация внутри сессии:** изменяющие операции одной сессии выполняются под её `RLock`; разные сессии работают параллельно. `inpaint-prompt` не блокирует event loop.
- **Ограничение общих ресурсов:** глобальные семафоры `STUDIO_COMPOSE_CONCURRENCY`, `STUDIO_INPAINT_CONCURRENCY`, `STUDIO_COMFY_CONCURRENCY`; внутри ComfyUI-клиента — отдельный `asyncio.Semaphore` и уникальные имена входов/выходов на каждую генерацию.
- **Клиент:** `epoch` и `AbortController` отменяют устаревшие ответы; UI не смешивает состояния сессий.
- **Дальше (этап 5):** реальная аутентификация вместо `X-Owner` и защищённый периметр. Подробный план — в `docs/IMPLEMENTATION_PLAN.md` и `docs/ARCHITECTURE.md`.

## Примечания

- Веса LaMa (~200 МБ) скачиваются при первом инпейнте в `~/.cache/torch/hub/checkpoints/big-lama.pt`
  (в GPU-контейнере — volume `lama-cache`) или заранее: `python scripts/download_models.py`.
  Без LaMa автоматически работает OpenCV.
- ONNX-детектор щита (~50 МБ) в репозиторий не коммитится и экспортируется
  `scripts/export_detector.py` (лицензия YOLO-World — AGPL-3.0); без модели
  сервер работает в `classic`-режиме. `classic` рассчитан на чистые сцены/синтетику,
  для реальных фото нужен ONNX. Docker-образ без смонтированного `models/` тоже
  использует `classic`.
- Локальный рабочий сервер на хосте: systemd user-юнит `albion-shop.service`
  (копия в `deploy/albion-shop.service`), `http://<host>:8015`, автозагрузка через
  `systemctl --user enable` + linger; ежедневный бэкап — `albion-shop-backup.timer`
  (копии в `deploy/albion-shop-backup.service/.timer`), архивы в
  `/media/alexice/TEST/albion-shop-backups`; см. `docs/DEPLOYMENT.md` §8 и
  `docs/RUNBOOK.md`.
- Режим промта требует запущенный ComfyUI с SD/SDXL-чекпойнтом; промт лучше писать
  на английском. Если нарисована маска — генерация идёт по ней, без маски кадр
  перерисовывается целиком. Для точного удаления по маске рекомендуется `LaMa`;
  для SDXL-Inpaint выберите `COMFYUI_WORKFLOW=sdxl-inpaint` (шаблон сам выберет
  чекпоинт `sd_xl_base_1.0_inpainting_0.1.safetensors`, если он есть в ComfyUI).
  Сравнение движков, лицензии весов и замеры на RTX 3060 — в
  [`docs/MODELS.md`](docs/MODELS.md).
- Повторная очистка применяется к уже очищенному фото; Undo/Redo в панели истории
  позволяют вернуться к любому из сохранённых шагов (до `STUDIO_HISTORY_LIMIT`).
- Путь `POST /api/v1/s/{sid}/export` не сохраняет `quad/params` в сессию: экспорт
  всегда использует переданную спецификацию. `compose` по-прежнему обновляет
  последние `quad/params` сессии для совместимости.
- До этапа 5 сервис не публикуется в интернет без аутентифицирующего reverse proxy.
- ES-модули требуют открытия UI по HTTP (не `file://`); FastAPI раздаёт `web/`
  как статику по `/` без сборщика. Горячие клавиши редактора: `B`/`E`/`P`/`O` —
  инструменты, `[`/`]` — размер кисти, `Ctrl+Z`/`Ctrl+Y` — штрихи, `1`–`4`, стрелки
  (со `Shift` — 10 px), `Tab`/`Shift+Tab` — активный угол, `Ctrl+Alt+Z`/`Ctrl+Alt+Shift+Z`
  — параметры композита.
