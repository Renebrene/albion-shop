# RUNBOOK «Фотомонтаж» (Albion Shop)

Эксплуатация локального сервера и данных: быстрые проверки, логи, метрики и
алерты, резервное копирование/восстановление, типовые инциденты. Команды
выполняются на рабочем хосте (`alexice@NEURO`) из каталога проекта:

```bash
cd /home/alexice/projects/albion-shop
```

## 1. Что где лежит

| Что | Где |
|---|---|
| Код | `/home/alexice/projects/albion-shop` |
| Рабочий `.env` | `/home/alexice/projects/albion-shop/.env` (gitignored) |
| Сессии и SQLite | `STUDIO_TEMP` → `/home/alexice/projects/albion-shop/temp` (`studio.db` + каталоги `<sid>/`) |
| ONNX-модель щита | `models/billboard-yolov8s-worldv2.onnx` (~47.8 МиБ, gitignored, AGPL-3.0) |
| Веса LaMa | `~/.cache/torch/hub/checkpoints/big-lama.pt` (~200 МБ) |
| Бэкапы | `STUDIO_BACKUP_DIR` → `/media/alexice/TEST/albion-shop-backups` (внешний диск, gitignored) |
| systemd-юнит сервера | `deploy/albion-shop.service` → `~/.config/systemd/user/albion-shop.service` |
| Таймер бэкапа | `deploy/albion-shop-backup.{service,timer}` → `~/.config/systemd/user/` |
| Алерты Prometheus | `deploy/prometheus-alerts.yml` |

> В user-каталоге systemd уже есть **чужие** юниты с именами `albion-backup.*`
> (сервис `albion-files`) и `scene-backup.*`, `albion-monitoring-backup.*`,
> `albion-locator-backup.*`. Наши юниты называются только `albion-shop*` —
> не перезаписывайте `albion-backup.service`/`.timer` при обновлении!

## 2. Быстрая проверка состояния

```bash
systemctl --user is-active albion-shop.service          # active
systemctl --user is-enabled albion-shop.service         # enabled (автозагрузка)
loginctl show-user "$USER" -p Linger                    # Linger=yes
curl -fsS http://127.0.0.1:8015/healthz                 # {"ok":true}
curl -fsS http://127.0.0.1:8015/readyz                  # {"ready":true,"db":true,"storage":true,...}
curl -fsS http://127.0.0.1:8015/api/v1/caps | .venv/bin/python -m json.tool | head -40
curl -fsS http://127.0.0.1:8015/metrics | grep -E '^studio_|^process_'
systemctl --user list-timers albion-shop-backup.timer --no-pager
```

`/caps`: `lama=true`, `cuda=true`, `shield.active="ml-onnx"` — штатная GPU-конфигурация
с ONNX-моделью; `shield.active="classic"` — модель не найдена (работает fallback,
качество на реальных фото низкое — см. `MODELS.md` §7).

## 3. Логи и рестарт

```bash
# Логи сервера: JSON-строки с request_id/owner/method/path/status/ms
journalctl --user -u albion-shop.service -n 100 --no-pager
journalctl --user -u albion-shop.service -f

# Только ошибки 5xx/exception за последний час
journalctl --user -u albion-shop.service --since '1 hour ago' --no-pager \
  | grep -E '"status":5|"exc"|"level": "ERROR"'

systemctl --user restart albion-shop.service
curl -fsS http://127.0.0.1:8015/healthz && curl -fsS http://127.0.0.1:8015/readyz
```

Рестарт безопасен: сессии, задачи, история, пресеты и `quad/params` хранятся в
SQLite/каталогах сессий; незавершённые задачи помечаются «прервано» при старте.
Активная операция в момент рестарта прерывается (её повторяют из UI).

Временный сервер для отладки без systemd — на другом порту:

```bash
.venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8016
```

## 4. Метрики `/metrics` и алерты

`GET /metrics` (Prometheus text 0.0.4; на хосте — `:8015/metrics`, наружу не
публиковать) отдаёт:

| Метрика | Тип | Смысл |
|---|---|---|
| `studio_http_requests_total{method,route,status}` | counter | Запросы по шаблону маршрута (без `sid`/`job_id`/имени пресета) |
| `studio_http_errors_total{status}` | counter | Ответы 4xx/5xx по коду |
| `studio_http_request_duration_seconds_{bucket,sum,count}{method,route}` | histogram | Латентность, бакеты 5 мс…60 с |
| `studio_http_requests_in_flight` | gauge | Запросы в обработке сейчас |
| `studio_uptime_seconds` | gauge | Аптайм процесса приложения |
| `studio_jobs{kind,status}` | gauge | Задачи в SQLite по виду и статусу |
| `studio_job_queue_depth{kind}` | gauge | `queued + running` по видам (`inpaint`, `prompt`) |
| `studio_sessions`, `studio_storage_bytes`, `studio_storage_max_bytes` | gauge | Сессии и занятое место под квоту |
| `process_resident_memory_bytes` | gauge | Текущий RSS процесса |
| `studio_disk_free_bytes`, `studio_disk_total_bytes`, `studio_disk_used_ratio` | gauge | ФС каталога сессий |
| `studio_gpu_available`, `studio_gpu_memory_used_bytes`, `studio_gpu_memory_total_bytes` | gauge | GPU через `nvidia-smi` (без импорта torch/CUDA-контекста) |
| `studio_lama_ready`, `studio_comfyui_up` | gauge | Готовность LaMa и последний известный статус ComfyUI |

`/metrics` сам себя не учитывает, чтобы scraping не раздувал счётчики.

Пример scrape-конфигурации Prometheus:

```yaml
scrape_configs:
  - job_name: albion-shop
    scrape_interval: 30s
    static_configs:
      - targets: ["127.0.0.1:8015"]
```

Алерты — `deploy/prometheus-alerts.yml` (подключить в `rule_files`). Покрывают:
недоступность (`up == 0`), долю 5xx > 5% за 10 мин, p95 латентности > 2.5 с,
заполнение ФС > 80% / 90%, заполнение квоты сессий > 90%, очередь задач > 10,
недоступность ComfyUI, отсутствие GPU и заполнение VRAM > 92%.

Полезные запросы для дашборда:

```promql
# RPS по маршрутам
sum by (route) (rate(studio_http_requests_total[5m]))
# Доля 5xx
sum(rate(studio_http_requests_total{status=~"5.."}[5m]))
  / clamp_min(sum(rate(studio_http_requests_total[5m])), 1e-9)
# p95 латентности
histogram_quantile(0.95, sum by (le) (rate(studio_http_request_duration_seconds_bucket[5m])))
# Очередь и память
sum(studio_jobs{status="queued"}); sum(studio_jobs{status="running"})
process_resident_memory_bytes / 1024 / 1024
```

Примечания:
- `studio_gpu_available` использует `nvidia-smi`: если его нет в PATH, будет 0
  (для CPU-only хоста этот алерт отключите/удалите).
- `studio_comfyui_up` появляется после первого `/caps` (или запроса к UI);
  отсутствие серии ≠ падение ComfyUI. Дополнительно проверяйте `/readyz`.
- Бэкап не отдаёт метрик в `/metrics`; его контролируют таймер/журнал (раздел 5)
  и внешний мониторинг каталога `STUDIO_BACKUP_DIR` (например, node_exporter
  textfile или отдельная проверка `find ... -mtime -2`).

## 5. Бэкап и восстановление

### 5.1. Автоматический бэкап

```bash
systemctl --user list-timers albion-shop-backup.timer --no-pager
systemctl --user start albion-shop-backup.service          # внеочередной запуск
journalctl --user -u albion-shop-backup.service -n 20 --no-pager
ls -lh /media/alexice/TEST/albion-shop-backups/
```

Таймер: ежедневно **03:30** (`OnCalendar=*-*-* 03:30:00`, `Persistent=true`,
случайный разброс 15 мин) запускает `scripts/backup.py` из `.venv` с `.env`.
Скрипт берёт online-снимок SQLite (WAL не блокируется, снимок без `-wal/-shm`),
сессии (без `exports/`, `*.tmp`, скрытых файлов), пишет `manifest.json` с
размерами и sha256, сжимает в `studio-backup-<UTC>.tar.gz` атомарно (`.partial`
→ rename) и оставляет `STUDIO_BACKUP_KEEP=14` последних архивов.

Ручной запуск в другой каталог:

```bash
.venv/bin/python scripts/backup.py --dest /path/to/backups --keep 7
# или с явными путями:
.venv/bin/python scripts/backup.py \
  --temp "$PWD/temp" --db "$PWD/temp/studio.db" --dest /media/alexice/TEST/albion-shop-backups
```

Хранение вне хоста: `STUDIO_BACKUP_DIR` указывает на внешний диск
`/media/alexice/TEST/albion-shop-backups` (другое устройство, не системный SSD).
Дополнительно рекомендуется синхронизировать каталог на другой сервер/облако,
например `rclone sync /media/alexice/TEST/albion-shop-backups remote:albion-shop-backups`
или `rsync -a --delete ... user@host:/backups/albion-shop/` (по cron/таймеру).
Архивы не подписаны: sha256 защищает от порчи, но не от злонамеренной подмены —
доступ к каталогу бэкапов должен быть только у администратора.

### 5.2. Проверка архива без записи

```bash
A=$(ls -t /media/alexice/TEST/albion-shop-backups/studio-backup-*.tar.gz | head -1)
.venv/bin/python scripts/restore.py "$A" --verify-only
```

Проверяются: целостность gzip/tar, точное совпадение состава с манифестом (нет
лишних файлов/ссылок/каталогов), пути без `..`/абсолюта, размеры и sha256 всех
файлов, `PRAGMA integrity_check`, наличие таблиц `sessions`/`jobs`.

### 5.3. Восстановление (учения)

> **Правило:** восстанавливаем в отдельный каталог и проверяем, а рабочий
> `temp/` заменяем только при реальной аварии, предварительно остановив сервис.

```bash
# 1. Остановить сервер (если восстанавливаем в рабочий temp/)
systemctl --user stop albion-shop.service

# 2. Восстановить в новый каталог
.venv/bin/python scripts/restore.py "$A" --target /home/alexice/projects/albion-shop/temp-restored

# 3. Проверить восстановленные данные временным сервером на другом порту
STUDIO_TEMP="$PWD/temp-restored" STUDIO_DB="$PWD/temp-restored/studio.db" \
  .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8016 &
curl -fsS http://127.0.0.1:8016/api/v1/sessions | .venv/bin/python -m json.tool | head
curl -fsS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:8016/files/<sid>/source.png"
kill %1

# 4. Замена рабочего каталога: сервис остановлен; старый temp сохраняется как .bak-*
.venv/bin/python scripts/restore.py "$A" --target "$PWD/temp" --force
systemctl --user start albion-shop.service
curl -fsS http://127.0.0.1:8015/readyz
```

`restore.py` откажется писать в непустой каталог без `--force`; с `--force`
прежний каталог переименовывается в `<target>.bak-<UTC>` (не удаляется).
Восстановленный `studio.db` проверяется до подмены каталога; при любой ошибке
цель остаётся нетронутой.

Последнее учение (25.12.2026): архив `studio-backup-20261225T172035Z.tar.gz`
(81 МБ, 2 сессии, 1 задача, 15 файлов) проверен `--verify-only`, восстановлен в
`/tmp/opencode/restore-drill`, `PRAGMA integrity_check = ok`; сервис перезапущен
с новым кодом `/metrics` — `active`, `/readyz` → 200.

### 5.4. Политика хранения

- TTL черновиков — `STUDIO_TTL_DRAFTS_DAYS=7`, закреплённых — 30 дней, квота —
  `STUDIO_MAX_GB` (на хосте 20 ГБ); фоновая очистка раз в час и при старте.
- Бэкапы — 14 последних ежедневных архивов (≈2 недели); при переходе на другой
  носитель проверьте свободное место: `df -h /media/alexice/TEST`.
- Экспортированные файлы (`exports/`) временные (удаляются после отдачи) и в
  бэкап не входят; результаты очистки лежат в `history/` и входят.
- Журналы systemd — по политике journald; персональные данные (фото клиентов)
  не покидают каталог сессий/бэкапов, доступ к ним — только у владельца хоста.

## 6. Типовые инциденты

| Симптом | Что проверить / действия |
|---|---|
| `/readyz` 503 | `journalctl --user -u albion-shop.service`; `svc` проверяет БД (`PRAGMA`), запись в `STUDIO_TEMP`, права/место на диске. При повреждении БД — остановить сервис, сохранить `temp/`, восстановить последний проверенный архив в новый каталог и подменить. |
| Диск заполнен (`studio_disk_used_ratio` > 0.8, загрузка → 507) | `du -sh temp/* | sort -h`; `POST /api/v1/system/cleanup` удалит по TTL/квоте; удалить старые сессии `DELETE /api/v1/s/{sid}`; почистить старые архивы вручную только после проверки свежего; `df -h` и `journalctl --disk-usage`. |
| Очередь задач растёт / задачи висят | `curl -s :8015/metrics | grep studio_job_queue_depth`; `journalctl -f` — искать «Задача ... завершилась ошибкой»; при зависшем ComfyUI задачи ждут GPU-слот — перезапустить ComfyUI/проверить `COMFYUI_URL`; при необходимости `systemctl --user restart albion-shop.service` (активные задачи помечаются прерванными). |
| ComfyUI недоступен | В режиме маски сервис работает без него (OpenCV/LaMa); `/caps.comfyui=false`; проверить `curl -fsS http://127.0.0.1:8188/system_stats` и запуск ComfyUI. |
| Ошибки 5xx > 5% | Найти `request_id` в логах по `status:5`/`exc`, воспроизвести запрос; проверить свободное место, память (`process_resident_memory_bytes`), GPU VRAM, доступность ComfyUI; при нехватке памяти — уменьшить `STUDIO_COMPOSE_CONCURRENCY`/`STUDIO_INPAINT_CONCURRENCY`, перезапустить сервис. |
| Автопоиск не находит щит | `/caps.shield.active`: `ml-onnx` — модель есть; `classic` — нет ONNX-файла (экспортировать `scripts/export_detector.py`); на сложных фото возможны пропуски (26/30 на новой базе) — выставить углы вручную/повторить. |
| Бэкап не создался | `journalctl --user -u albion-shop-backup.service`; проверить, смонтирован ли `/media/alexice/TEST`, права на `STUDIO_BACKUP_DIR`, свободное место; запустить `scripts/backup.py` вручную. |
| Подозрение на утечку/несанкционированный доступ | Сервис до этапа 5 без аутентификации; немедленно закрыть порт 8015 файрволом/остановить сервис (`systemctl --user stop albion-shop.service`), сменить пароли, проверить журналы запросов (`journalctl --user -u albion-shop.service`), сохранить логи и бэкап до разбора. |

## 7. Обновление кода/моделей

```bash
cd /home/alexice/projects/albion-shop
git pull --ff-only                    # main синхронизирован с origin
# зависимости при изменении requirements*.txt:
.venv/bin/pip install -r server/requirements-dev.txt
# веса (если нужно):
/home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py
.venv/bin/python scripts/download_models.py
make lint && make test                # ruff/mypy/ESLint + pytest
systemctl --user restart albion-shop.service
curl -fsS http://127.0.0.1:8015/readyz
systemctl --user start albion-shop-backup.service   # свежий бэкап после обновления
```

Откат: `git checkout <предыдущий коммит>` (или `git revert`), рестарт сервиса,
при необходимости восстановление данных из архива (раздел 5.3).
