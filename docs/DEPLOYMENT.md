# Развёртывание «Фотомонтаж» (M4)

> Документ описывает развёртывание версии **M4 + M5 (начало)**: после этапов 0–4
> (SQLite/задачи, провайдеры инпейнтинга и ComfyUI, UX этапа 4, автопоиск щита 4.3)
> и задач 5.3–5.4 (бэкап/восстановление и `/metrics` Prometheus).
> Сервис пока **не имеет аутентификации**: по умолчанию он слушает только
> `127.0.0.1` (локальный systemd-запуск на хосте — `0.0.0.0:8015` для доверенной
> LAN) и не предназначен для публикации в интернет. Защищённый периметр
> (reverse proxy с TLS и аутентификацией) — ещё не сделан (5.1); `X-Owner`
> разделяет клиентов, но не заменяет аутентификацию.
> Эксплуатация (логи, `/metrics`, алерты, бэкап/восстановление, инциденты) —
> [`RUNBOOK.md`](RUNBOOK.md).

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
- Автопоиск щита (4.3): ONNX-модель `models/billboard-yolov8s-worldv2.onnx`
  (~47.8 МиБ, AGPL-3.0) в git не хранится. Экспорт —
  `scripts/export_detector.py` в окружении с `ultralytics` (например, venv
  `albion-photobase`); без модели сервер использует контурный `classic`-fallback.
  Подробности и метрики — [`MODELS.md`](MODELS.md) §7.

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
- Метрики: `GET /metrics` (Prometheus text 0.0.4; HTTP-счётчики/латентность/ошибки,
  очередь задач, сессии, память, диск, GPU через `nvidia-smi`) и `/readyz`;
  scrape-конфиг, алерты (`deploy/prometheus-alerts.yml`) и запросы — `RUNBOOK.md` §4.
- Бэкап (5.3): `scripts/backup.py` снимает online-снимок SQLite (`sqlite3.backup`,
  без остановки и без `-wal/-shm`) и сессии в `studio-backup-<UTC>.tar.gz` с
  `manifest.json` (размеры/sha256), ротацией (`STUDIO_BACKUP_KEEP=14`) и атомарной
  записью; `scripts/restore.py` проверяет архив (`--verify-only`) и восстанавливает
  в отдельный каталог (`--target DIR`; непустая цель — только с `--force`, старая
  сохраняется как `<target>.bak-<UTC>`). Хранение — вне системного диска:
  `STUDIO_BACKUP_DIR=/media/alexice/TEST/albion-shop-backups`. Полная процедура и
  учения — `RUNBOOK.md` §5. Для Docker-развёртывания без скриптов можно копировать
  volume `studio-temp` после остановки сервиса и `lama-cache` при офлайн-режиме.

## 7. Ограничения (M4)

- Нет аутентификации: `X-Owner` разделяет клиентов, но не является границей
  безопасности; защищённый периметр — этап 5.
- Владелец и список сессий проверяются на всех маршрутах, но заголовок можно подделать.
- Отмена задач кооперативная (ComfyUI `/interrupt` не вызывается, чтобы не рвать
  общий GPU-слот); активная задача после перезагрузки страницы подхватывается
  (`resumeActiveJob` в `web/js/jobs.js`).
- Метрики Prometheus (`/metrics`) и алерты сделаны (5.4), но нет защищённого
  периметра (5.1), контейнерных lock-файлов/лимитов (5.2), нагрузочного теста (5.6)
  и пилота (5.7).
- Пользовательские тесты 4.8 на 10–15 реальных фото с монтажёрами ещё не проведены.
- ONNX-детектор щита (YOLO-World, AGPL-3.0) требует отдельного экспорта весов;
  на сложных городских фото возможны пропуски/лишние кандидаты (см. `MODELS.md` §7).

## 8. Локальный запуск на хосте (systemd user, порт 8015)

На рабочей машине сервис запущен как **systemd user** юнит `albion-shop.service`
с автозагрузкой при старте системы (включён linger пользователя):

```bash
# 1. Окружение и веса
cp .env.example .env          # STUDIO_TEMP, квоты, STUDIO_SHIELD_*, COMFYUI_URL
# ONNX-модель детектора (в git не хранится):
/home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py
# GPU-профиль LaMa (опционально; без него — OpenCV):
uv pip install --python .venv/bin/python --index-url https://download.pytorch.org/whl/cu130 \
  torch==2.13.0 torchvision==0.28.0
uv pip install --python .venv/bin/python --no-deps simple-lama-inpainting==0.1.2
.venv/bin/python scripts/download_models.py

# 2. Юнит (копия лежит в deploy/albion-shop.service)
mkdir -p ~/.config/systemd/user
cp deploy/albion-shop.service ~/.config/systemd/user/albion-shop.service

# 3. Автозагрузка и запуск
sudo loginctl enable-linger "$USER"     # user-менеджер стартует при загрузке ОС
systemctl --user daemon-reload
systemctl --user enable --now albion-shop.service
systemctl --user status albion-shop.service --no-pager -l
curl -fsS http://127.0.0.1:8015/healthz
curl -fsS http://127.0.0.1:8015/api/v1/caps   # shield.active, lama, cuda

# 4. Логи и проверка автозагрузки
journalctl --user -u albion-shop.service -f
systemctl --user is-enabled albion-shop.service
systemctl --user restart albion-shop.service && curl -fsS http://127.0.0.1:8015/healthz
curl -fsS http://127.0.0.1:8015/readyz
curl -fsS http://127.0.0.1:8015/metrics | grep -E '^studio_|^process_'

# 5. Ежедневный бэкап (03:30, Persistent=true; архивы на внешнем диске)
#    ВНИМАНИЕ: имена albion-shop* — не пересекаются с чужими albion-backup.* (albion-files)
cp deploy/albion-shop-backup.service deploy/albion-shop-backup.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now albion-shop-backup.timer
systemctl --user start albion-shop-backup.service
systemctl --user list-timers --all --no-pager | grep -i backup
journalctl --user -u albion-shop-backup.service -n 20 --no-pager
```

Содержимое юнита (`deploy/albion-shop.service`):

```ini
[Unit]
Description=Albion Shop — Фотомонтаж (FastAPI/uvicorn, порт 8015)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/alexice/projects/albion-shop
EnvironmentFile=-/home/alexice/projects/albion-shop/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/home/alexice/projects/albion-shop/.venv/bin/python -m uvicorn server.main:app --host 0.0.0.0 --port 8015
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
```

Примечания:
- `WorkingDirectory` важен: относительные пути `.env` (`STUDIO_TEMP=temp`,
  `STUDIO_SHIELD_MODEL=models/...`) и `models/` разрешаются от корня проекта.
- `0.0.0.0:8015` открывает сервис в локальной сети **без аутентификации**;
  используйте только в доверенной сети или закройте reverse proxy с TLS/auth
  (этап 5). Для доступа только с этой машины замените хост на `127.0.0.1`.
- На хосте заняты 8000 (`albion-backend`), 8010 (`albion-photobase`), 8081
  (портал), 8188 (ComfyUI); для «Фотомонтажа» выбран свободный **8015**.
- Проверка реального сценария: `POST /api/v1/s` (в т.ч. MPO-фото камер из
  `/media/alexice/TEST/новаябазафото`) → `POST /api/v1/s/{sid}/detect-shield` →
  `repl` → `compose` → `export`; живые замеры — в `MODELS.md` §7.2.
- Docker-образ без смонтированного `models/` работает с `classic`-детектором;
  для ML внутри контейнера смонтируйте ONNX-файл и задайте `STUDIO_SHIELD_MODEL`.
- `STUDIO_BACKUP_DIR` (в `.env`) указывает на внешний диск
  `/media/alexice/TEST/albion-shop-backups`, `STUDIO_BACKUP_KEEP=14`; таймер
  `albion-shop-backup.timer` (03:30, `Persistent=true`, случайный разброс 15 мин)
  запускает `scripts/backup.py` из `.venv`. **Важно:** в `~/.config/systemd/user/`
  уже есть юниты `albion-backup.*` (сервис `albion-files`), `scene-backup.*`,
  `albion-monitoring-backup.*`, `albion-locator-backup.*` — наши файлы обязаны
  называться `albion-shop-backup.*` и не перезаписывать их.
- Внешний диск `/media/alexice/TEST` должен быть смонтирован до запуска таймера;
  если его нет, бэкап упадёт с ошибкой в журнале `albion-shop-backup.service`
  (проверка — `RUNBOOK.md` §5–6). Дополнительно синхронизируйте архивы на другой
  носитель/сервер (см. `RUNBOOK.md` §5.1).
