# Фотомонтаж — `albion-shop`

Веб-инструмент для фотомонтажа рекламных щитов:

1. **Удаление лишних объектов** (ветки, провода и т. п.) по маске — LaMa / OpenCV — или по текстовому промту через ComfyUI. Есть история очистки с Undo/Redo.
2. **Замена картинки на щите** — вставка нового изображения по 4 углам (гомография OpenCV) с живой подгонкой цвета, освещения, зерна и растушёвки.
3. **Сравнение «до/после» и экспорт** результата в полном разрешении (PNG/JPEG) по актуальной спецификации `{base, quad, params, fmt}`.

> **Статус:** завершены **этап 0** (база, тесты, линтеры, CI) и **этап 1** —
> milestone **M1 «Надёжный MVP»**. Рабочее название UI — «Щит·Студия».
> Следующий шаг — этап 2: SQLite-персистентность сессий, задачи с прогрессом/отменой,
> TTL/квоты, полноценные владельцы сессий и API v1. Дорожная карта —
> [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md).

## Документация проекта

| Документ | Что внутри |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Актуальная архитектура M1 (модули, API v1, многоклиентность и конкурентность) + разбор базовой версии v0.1 |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Развёртывание M1: Docker CPU/GPU, настройки, LAN, обновление, ограничения |
| [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md) | Пошаговый план до продакшена, статусы этапов 0–1, требования multi-client |
| [`docs/REVIEW.md`](docs/REVIEW.md) | Рекомендации и находки ревью v0.1 (F-01…F-22) с приоритетами |

## Возможности M1

- **Безопасные загрузки:** только JPG/PNG/WebP, проверка лимита пикселей до декодирования, EXIF-ориентация, альфа на белом фоне, лимит размера по `Content-Length` и потоково (413), понятные 422 на битые файлы/JSON/маски/quad.
- **История очистки:** шаги `history/step_XXXX.png` + `history.json`, `GET/POST` API, кнопки Undo/Redo в UI; новый инпейнт после отмены отбрасывает redo-ветку; глубина ограничена `STUDIO_HISTORY_LIMIT`.
- **Экспорт по спецификации:** `POST /api/v1/s/{sid}/export` принимает `{base, quad, params, fmt}` и не зависит от последнего сохранённого compose; файл удаляется после отдачи.
- **Клиент без гонок:** `epoch` + `AbortController` для compose/inpaint/prompt, коалесцирующий live-предпросмотр, dirty-флаг отрисовки вместо постоянного `requestAnimationFrame`, redo штрихов маски.
- **Память под контролем:** композит считается по ROI (bbox quad + отступы), поле освещения — на уменьшенной копии; на 4096×2731 замер даёт ~0,8 с и пик RSS ~435 МБ.
- **Композит и preview согласованы:** общий код `pipeline.compose`, предпросмотр — тот же рецепт в масштабе `STUDIO_PREVIEW`.
- **Многоклиентная основа:** у каждой сессии свои каталог/файлы, `owner`, `RLock`; глобальные семафоры на CPU-композит, inpaint и ComfyUI; настройки лимитов через окружение.
- **Фронтенд без сборщика:** self-hosted шрифты (без Google Fonts), доступность (aria-label, фокус-ловушка в модалке), корректные disabled-состояния.

## Структура репозитория

```
albion-shop/
├── server/
│   ├── config.py            # pydantic-settings: лимиты, конкурентность, ComfyUI
│   ├── sessions.py          # Session (owner, RLock) и SessionStore (temp/<sid>)
│   ├── history.py           # история очистки: apply/undo/redo, атомарные файлы
│   ├── pipeline.py          # загрузка/валидация, inpaint (LaMa/OpenCV), compose
│   ├── comfy.py             # HTTP-клиент ComfyUI (уникальные имена, семафор)
│   ├── main.py              # create_app(), API v1 + временные алиасы /api, статика
│   ├── requirements.txt     # runtime-пины (Python 3.12)
│   ├── requirements-dev.txt # + pytest/pytest-cov/ruff/mypy
│   └── requirements-gpu.txt # torch/torchvision/simple-lama-inpainting (INSTALL_LAMA=1)
├── web/
│   ├── index.html           # SPA-разметка (без сборщика)
│   ├── style.css            # тёмная тема «рекламный щит»
│   ├── app.js               # состояние, canvas-слои, маска, углы, live-предпросмотр
│   ├── fonts.css, fonts/    # self-hosted шрифты
├── tests/                   # pytest: pipeline, history, comfy, API smoke/конкурентность
├── scripts/bench_compose.py # бенчмарк 4096×2731: время и пик RSS
├── docs/                    # архитектура, деплой, план, ревью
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
npm ci                       # ESLint для web/ (нужен Node 20+)
cp .env.example .env         # при необходимости поправьте настройки
make run                     # uvicorn на 127.0.0.1:8000
# → http://127.0.0.1:8000
```

Без `make`:

```bash
uvicorn server.main:app --host 127.0.0.1 --port 8000
```

Для GPU-инпейнтинга LaMa дополнительно установите `server/requirements-gpu.txt`
(или соберите GPU-образ, см. ниже). Без LaMa автоматически используется OpenCV.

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
make test        # pytest с покрытием (65 тестов на M1, ~91% строк)
make lint        # ruff check + format --check, mypy server, node --check, ESLint
make fmt         # автоисправление ruff
make bench       # scripts/bench_compose.py — время и пик RSS
```

Готовый CI-воркфлоу лежит в `ci/github-actions-ci.yml` (ruff, mypy, pytest,
ESLint, сборка Docker-образа со smoke-проверкой `/healthz`). GitHub принимает
файлы `.github/workflows/*` только от токенов со scope `workflow`, поэтому
воркфлоу пока не активирован: после выдачи токену этого scope перенесите файл
в `.github/workflows/ci.yml` и запушьте.

## API (кратко)

Канонические пути — `/api/v1/...`; на время этапа 2 сохранены алиасы `/api/...`
(кроме `/files`). Подробности и коды ошибок — в `docs/ARCHITECTURE.md`.

| Метод и путь | Назначение |
|---|---|
| `GET /healthz` | liveness: `{"ok": true}` |
| `GET /api/v1/caps?force=0` | возможности: LaMa (пакет/веса), CUDA, ComfyUI, модель |
| `POST /api/v1/s` | создать сессию (multipart `file` → `source.png`) |
| `POST /api/v1/s/{sid}/repl` | загрузить замену (`replacement.png`) |
| `POST /api/v1/s/{sid}/inpaint` | удаление по маске `{mask, engine, dilate}` |
| `POST /api/v1/s/{sid}/inpaint-prompt` | генерация ComfyUI `{prompt, mask?, steps, denoise, seed, dilate}` |
| `POST /api/v1/s/{sid}/compose` | live-предпросмотр `{quad, params}` → `preview.jpg` |
| `POST /api/v1/s/{sid}/export` | экспорт `{quad, params, fmt, base}` → PNG/JPEG (stateless) |
| `GET /api/v1/s/{sid}/export-cleaned` | скачать текущий `cleaned.png` |
| `GET /api/v1/s/{sid}/history` | состояние истории очистки |
| `POST /api/v1/s/{sid}/undo-clean`, `/redo-clean` | отменить/повторить шаг очистки |
| `GET /files/{sid}/{name}` | только whitelist: `source.png`, `cleaned.png`, `replacement.png`, `preview.jpg`, `mask.png` |

## Переменные окружения

Полный список с комментариями — в [`.env.example`](.env.example); чтение —
`server/config.py`. Основные:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `STUDIO_TEMP` | `./temp` | корень сессий (в контейнере `/app/temp`) |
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
| `STUDIO_DEFAULT_OWNER` | `local` | владелец сессий до этапа 2 |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | адрес ComfyUI |
| `COMFYUI_CHECKPOINT` | пусто (первый из списка) | имя модели ComfyUI |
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
- **Дальше (этап 2):** реальные пользователи/владельцы, проверка прав на каждую сессию, квоты и TTL диска, очередь задач с прогрессом/отменой, персистентность в SQLite. Подробный план — в `docs/IMPLEMENTATION_PLAN.md` и `docs/ARCHITECTURE.md`.

## Примечания

- Веса LaMa (~200 МБ) скачиваются при первом инпейнте в `~/.cache/torch/hub/checkpoints/big-lama.pt`
  (в GPU-контейнере — volume `lama-cache`). Без LaMa автоматически работает OpenCV.
- Режим промта требует запущенный ComfyUI с SD/SDXL-чекпойнтом; промт лучше писать
  на английском. Если нарисована маска — генерация идёт по ней, без маски кадр
  перерисовывается целиком.
- Повторная очистка применяется к уже очищенному фото; Undo/Redo в панели истории
  позволяют вернуться к любому из сохранённых шагов (до `STUDIO_HISTORY_LIMIT`).
- Путь `POST /api/v1/s/{sid}/export` не сохраняет `quad/params` в сессию: экспорт
  всегда использует переданную спецификацию. `compose` по-прежнему обновляет
  последние `quad/params` сессии для совместимости.
- До этапа 5 сервис не публикуется в интернет без аутентифицирующего reverse proxy.
