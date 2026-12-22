# Развёртывание «Щит·Студии» (M2)

> Документ описывает развёртывание версии **M2** (после этапов 0–2).
> Сервис пока **не имеет аутентификации**: по умолчанию он слушает только
> `127.0.0.1` и не предназначен для публикации в интернет. Защищённый периметр
> (reverse proxy с TLS и аутентификацией) — этап 5; `X-Owner` разделяет клиентов,
> но не заменяет аутентификацию.

## 1. Что нужно

- Linux x86_64, Python 3.12+ (для нативного запуска) или Docker + Docker Compose.
- Для GPU-профиля: NVIDIA GPU (референс — RTX 3060 12 ГБ), драйвер и
  NVIDIA Container Toolkit.
- ComfyUI (опционально) — для режима текстового промта; адрес задаётся
  `COMFYUI_URL`. Без ComfyUI режим маски (OpenCV/LaMa) работает как обычно.
- Веса LaMa (~200 МБ) для GPU-профиля: скачиваются при первом инпейнте в
  `~/.cache/torch/hub/checkpoints/big-lama.pt` (в контейнере — `/app/.cache`).
  Надёжнее скачать заранее (с докачкой и проверкой размера):
  `python scripts/download_models.py` (или `--dest /app/.cache/.../big-lama.pt`).
  Если нужен офлайн-путь, положите файл заранее и задайте `LAMA_WEIGHTS`.
- ComfyUI: для SDXL-Inpaint положите чекпоинт
  `sd_xl_base_1.0_inpainting_0.1.safetensors` в `ComfyUI/models/checkpoints` и
  задайте `COMFYUI_WORKFLOW=sdxl-inpaint`; адаптер сам выберет его из шаблона.
  Движки, лицензии и рекомендации — в [`MODELS.md`](MODELS.md).

## 2. Docker Compose (рекомендуется)

### CPU-профиль (OpenCV)

```bash
cp .env.example .env        # по желанию: поправьте лимиты и адрес ComfyUI
docker compose up -d --build
docker compose ps           # STATUS должен стать healthy
curl -fsS http://127.0.0.1:8000/healthz
```

- Образ собирается на `python:3.12-slim-bookworm`, запускается от непривилегированного
  пользователя `app` (`uid 10001`), с `HEALTHCHECK` на `/healthz`.
- Порт по умолчанию публикуется только на `127.0.0.1:8000` (переменная `STUDIO_BIND`).
- Каталог сессий и SQLite (`studio.db`) — named volume `studio-temp` в `/app/temp`
  (переживает пересоздание контейнера; метаданные сессий и задач восстанавливаются
  после рестарта, история очистки лежит в каталогах сессий).
- `COMFYUI_URL` по умолчанию `http://host.docker.internal:8188` (ComfyUI на хосте);
  `extra_hosts` уже настроен.

### GPU-профиль (LaMa)

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build
```

- Сборка с `INSTALL_LAMA=1` ставит `server/requirements-gpu.txt`
  (`torch`, `torchvision`, `simple-lama-inpainting`). Версии torch/torchvision
  подбираются под CUDA хоста; при необходимости зафиксируйте их в отдельном
  lock-файле (этап 5).
- Веса и кэш torch хранятся в named volume `lama-cache` (`/app/.cache`).
- Проверка: `curl -fsS http://127.0.0.1:8000/api/v1/caps` — поля
  `lama_installed`, `lama_weights`, `lama`, `cuda`.

## 3. Нативный запуск

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r server/requirements-dev.txt        # runtime + тесты/линтеры
npm ci                                            # ESLint для web/
cp .env.example .env                              # настройки (можно не создавать)
uvicorn server.main:app --host 127.0.0.1 --port 8000
```

Для GPU-движка дополнительно: `pip install -r server/requirements-gpu.txt`.
Открыть `http://127.0.0.1:8000`.

## 4. Доступ из локальной сети

Пока нет аутентификации, не открывайте порт в интернет. Для доступа из LAN:

1. Поставьте reverse proxy (Caddy/Traefik/nginx) на отдельном хосте или на том же,
   слушающий только нужный интерфейс, с TLS и basic auth / OIDC.
2. Запустите сервис на loopback и проксируйте на него, либо (временно, в
   доверенной сети) задайте `STUDIO_BIND=0.0.0.0` в `.env` для compose.
3. Ограничьте размеры запросов на прокси согласованно с
   `STUDIO_MAX_UPLOAD_MB` (по умолчанию 40 МБ) и `STUDIO_MAX_JSON_MB` (16 МБ).

Полноценный периметр (аутентификация, rate limit, security headers, CSRF) —
этап 5 (`docs/IMPLEMENTATION_PLAN.md`).

## 5. Настройки

Все переменные перечислены в [`.env.example`](../.env.example) и читаются
`server/config.py` (pydantic-settings). Основные:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `STUDIO_TEMP` | `./temp` (в образе `/app/temp`) | каталог сессий и SQLite |
| `STUDIO_DB` | пусто → `$STUDIO_TEMP/studio.db` | файл SQLite (сессии, задачи) |
| `STUDIO_TTL_DRAFTS_DAYS` | `7` | TTL черновиков, дни (0 — отключить) |
| `STUDIO_TTL_PINNED_DAYS` | `30` | TTL закреплённых сессий, дни |
| `STUDIO_MAX_GB` | `10` | квота каталога сессий, ГБ (0 — без квоты) |
| `STUDIO_MAX_UPLOAD_MB` | `40` | лимит загружаемого файла, МБ (1…512) |
| `STUDIO_MAX_PIXELS` | `60000000` | лимит пикселей исходника/замены до декодирования |
| `STUDIO_MAX_SIDE` | `4096` | максимальная сторона после нормализации |
| `STUDIO_PREVIEW` | `1400` | сторона живого предпросмотра |
| `STUDIO_HISTORY_LIMIT` | `10` | глубина истории очистки (шагов undo/redo) |
| `STUDIO_LAMA_SIDE` | `2048` | рабочая сторона кадра для LaMa |
| `STUDIO_MAX_JSON_MB` | `16` | лимит JSON-тела (маски data-URL) |
| `STUDIO_COMPOSE_CONCURRENCY` | `2` | одновременных CPU-композитов (preview/export) |
| `STUDIO_INPAINT_CONCURRENCY` | `2` | одновременных операций удаления (OpenCV/LaMa) |
| `STUDIO_COMFY_CONCURRENCY` | `1` | одновременных генераций в ComfyUI (GPU-слот) |
| `STUDIO_GPU_CONCURRENCY` | `1` | единый GPU-слот для LaMa и ComfyUI; остальные задачи ждут с сообщением в очереди |
| `STUDIO_DEFAULT_OWNER` | `local` | владелец сессий до появления пользователей (этап 2) |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | адрес ComfyUI |
| `COMFYUI_CHECKPOINT` | пусто | якорь модели; пусто — первый чекпойнт из ComfyUI |
| `COMFYUI_WORKFLOW` | `default` | шаблон воркфлоу из `server/workflows/*.json` |
| `COMFYUI_TIMEOUT` | `240` | таймаут ожидания генерации, с |
| `STUDIO_ENABLE_DOCS` | `false` | включить `/docs` и OpenAPI |
| `STUDIO_LOG_LEVEL` | `INFO` | уровень логов |

Память и конкурентность: один композит 4096×2731 занимает пик RSS ~435 МБ
(замер `scripts/bench_compose.py`); при `STUDIO_COMPOSE_CONCURRENCY=2`
закладывайте не менее 1–1,5 ГБ RAM сверх базового процесса. Для машины с
небольшой памятью уменьшите число слотов.

## 6. Обновление и обслуживание

- Обновление кода: `git pull && docker compose up -d --build` (или
  `docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d --build`).
- Логи: `docker compose logs -f studio` (JSON-логи и request_id — этап 2).
- Проверка живости: `GET /healthz` → `{"ok":true}`; готовность (БД, запись на диск,
  последний статус ComfyUI): `GET /readyz`; возможности движков:
  `GET /api/v1/caps?force=1`.
- Хранение: TTL и квота настраиваются (`STUDIO_TTL_*`, `STUDIO_MAX_GB`), фоновая
  очистка работает при старте и раз в час; отчёт — `GET /api/v1/system/storage`,
  ручная очистка — `POST /api/v1/system/cleanup`. При переполнении загрузка получает 507.
  Сессию можно закрепить (`POST /api/v1/s/{sid}/pin`) или удалить (`DELETE`).
- Очистка: каталоги сессий удаляются по TTL/квоте (фоновая задача раз в час) или
  вручную через `POST /api/v1/system/cleanup`; не удаляйте каталоги у работающего
  сервиса руками.
- Бэкап: копируйте volume `studio-temp` (каталоги сессий + `studio.db`; для
  консистентности лучше остановить сервис) и `lama-cache` при офлайн-развёртывании.
  Восстановление — вернуть volume и запустить сервис; записи БД без каталогов
  отбрасываются при старте.

## 7. Ограничения M2

- Нет аутентификации: `X-Owner` разделяет клиентов, но не является границей
  безопасности; защищённый периметр — этап 5.
- Владелец и список сессий проверяются на всех маршрутах, но заголовок можно подделать.
- Активная задача после перезагрузки страницы продолжает выполняться на сервере,
  однако UI её заново не подхватывает; отмена — кооперативная (ComfyUI `/interrupt`
  не вызывается, чтобы не рвать общий GPU-слот).
- Нет метрик Prometheus (этап 5).
