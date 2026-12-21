# Развёртывание «Щит·Студии» (черновик этапа 1)

> Документ описывает развёртывание версии **M1** (после этапов 0–1).
> Сервис пока **не имеет аутентификации**: по умолчанию он слушает только
> `127.0.0.1` и не предназначен для публикации в интернет. Защищённый периметр
> (reverse proxy с TLS и аутентификацией) — этап 5 плана; владельцы сессий и
> полноценные лимиты пользователей — этап 2.

## 1. Что нужно

- Linux x86_64, Python 3.12+ (для нативного запуска) или Docker + Docker Compose.
- Для GPU-профиля: NVIDIA GPU (референс — RTX 3060 12 ГБ), драйвер и
  NVIDIA Container Toolkit.
- ComfyUI (опционально) — для режима текстового промта; адрес задаётся
  `COMFYUI_URL`. Без ComfyUI режим маски (OpenCV/LaMa) работает как обычно.
- Веса LaMa (~200 МБ) для GPU-профиля: скачиваются при первом инпейнте в
  `~/.cache/torch/hub/checkpoints/big-lama.pt` (в контейнере — `/app/.cache`).
  Если нужен офлайн-путь, положите файл заранее и задайте `LAMA_WEIGHTS`.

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
- Каталог сессий — named volume `studio-temp` в `/app/temp` (переживает
  пересоздание контейнера, но **не** перезапуск процесса с точки зрения метаданных:
  список сессий хранится в памяти до этапа 2).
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
| `STUDIO_TEMP` | `./temp` (в образе `/app/temp`) | каталог сессий |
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
| `STUDIO_DEFAULT_OWNER` | `local` | владелец сессий до появления пользователей (этап 2) |
| `COMFYUI_URL` | `http://127.0.0.1:8188` | адрес ComfyUI |
| `COMFYUI_CHECKPOINT` | пусто | якорь модели; пусто — первый чекпойнт из ComfyUI |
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
- Проверка живости: `GET /healthz` → `{"ok":true}`; возможности движков:
  `GET /api/v1/caps?force=1`.
- Очистка: каталоги сессий в volume `studio-temp` автоматически **не** удаляются
  (TTL/квоты — этап 2). Для ручной очистки остановите сервис и удалите volume
  или старые каталоги внутри него; не удаляйте каталоги у работающего сервиса.
- Бэкап: до этапа 2 достаточно периодически копировать volume `studio-temp`
  (и `lama-cache` при офлайн-развёртывании, чтобы не скачивать веса заново).
  Процедура резервного копирования и восстановления SQLite появится в этапе 5.

## 7. Ограничения M1

- Нет аутентификации и разграничения пользователей: `owner` сессий пока
  условный (`STUDIO_DEFAULT_OWNER`), владение и проверка прав — этап 2.
- Сессии и история очистки существуют только пока жив процесс: файлы на диске
  остаются, но после рестарта сервер их не находит (SQLite — этап 2).
- Долгие операции (ComfyUI) не имеют очереди, прогресса и отмены (этап 2);
  `inpaint-prompt` держит HTTP-запрос до завершения генерации.
- Нет TTL/квот диска и метрик Prometheus (этапы 2 и 5).
