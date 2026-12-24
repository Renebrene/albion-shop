# Модели удаления и поиска объектов, лицензии (этапы 3.7 и 4.3)

> Проверка выполнена 22.12.2026 на реальной машине: **NVIDIA RTX 3060 12 ГБ**,
> CUDA (torch 2.13.0+cu130), ComfyUI 0.32 (`http://127.0.0.1:8188`),
> Python 3.12. Все замеры удаления — из `scripts/check_models.py`; сырые
> результаты и монтаж «до/после» лежат в [`docs/assets/models37/`](assets/models37/).
> Раздел 7 добавлен по итогам этапа 4.3 (автопоиск щита): ONNX-детектор
> YOLO-World, замеры LaMa на кропах щитов и сравнение с `albion-photobase`.

## 1. Итоговая рекомендация

| Задача | Рекомендуемый движок | Почему |
|---|---|---|
| Удалить тонкие объекты по маске (ветки, провода, мусор) | **LaMa** (`lama`) | Лучшее качество на всех 3 сценах (PSNR 24.12 дБ, SSIM 0.78), ~0.8 с на кадр 768×512 и 1.2 с на 12 Мп, Apache 2.0, работает без ComfyUI |
| Нет GPU / пакета LaMa | **OpenCV Telea** (`opencv`) | Fallback по умолчанию: ~20 мс, без весов, но заметно грубее (PSNR 19.91 дБ, SSIM 0.65) |
| Нужен генеративный inpaint с промтом (крупные дыры, замена фона) | **SDXL-Inpaint 0.1** (`COMFYUI_WORKFLOW=sdxl-inpaint`) | Официальный inpaint-чекпоинт, OpenRAIL++-M, ~27 с на 768×512; **не рекомендуется для тонких объектов** — уступает LaMa по PSNR/SSIM |
| Альтернатива LaMa в ComfyUI | **MAT** (`mat`, `comfyui-inpaint-nodes`) | Качество между OpenCV и LaMa, ~0.9 с; но лицензия **только research / non-commercial** |
| Перерисовать кадр целиком без маски | любой SDXL-чекпоинт (`default`) | Штатный режим текстового промта; для удаления по маске не используется |
| Найти рекламный щит на фото (4.3) | **YOLO-World v2 ONNX** (`ml-onnx`, через `cv2.dnn`) | 100% hit@0.5 на val, ~170 мс/фото на CPU, не требует torch/GPU; на сложных городских фото без модели остаётся контурный fallback `classic` (для синтетики/чистых сцен) |

**FLUX.1 Fill dev не проверялся и адаптером не поддерживается:** веса не
скачивались (7–12+ ГБ, нужна отдельная FLUX-архитектура загрузки и
`Flux`-специфичный граф), лицензия **non-commercial**. Это ограничение
зафиксировано в [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md).

## 2. Движки, веса и лицензии

| Движок / компонент | Где лежит / откуда берётся | Размер | Лицензия | Статус |
|---|---|---|---:|---|---|
| OpenCV `cv2.inpaint` (Telea) | входит в `opencv-python-headless` | — | Apache 2.0 (OpenCV) | Проверен, fallback |
| LaMa `big-lama.pt` | `~/.cache/torch/hub/checkpoints/big-lama.pt` (или `LAMA_WEIGHTS`); `scripts/download_models.py` | 205.8 МБ | Apache 2.0 (модель); `simple-lama-inpainting` — Apache 2.0 | Проверен на GPU, **рекомендован** |
| MAT `MAT_Places512_G_fp16.safetensors` | ComfyUI `models/inpaint/` + custom nodes `comfyui-inpaint-nodes` | ~0.2–0.5 ГБ | **CC BY-NC / research only** (модель); `comfyui-inpaint-nodes` — **GPL-3.0** | Проверен на GPU; только для некоммерческого/research использования |
| SDXL-Inpaint 0.1 `sd_xl_base_1.0_inpainting_0.1.safetensors` | ComfyUI `models/checkpoints/` (скачан с HF-зеркала `wsgoxian/...`, оригинал Stability AI) | 6.94 ГБ | **CreativeML OpenRAIL++-M** (Stability AI) | Проверен на GPU, шаблон `sdxl-inpaint` |
| Juggernaut XL v8 `juggernautXL_v8Rundiffusion.safetensors` | ComfyUI `models/checkpoints/` | ~6.5 ГБ | **OpenRAIL-M** | Используется для генерации тестовых сцен и обычного промта |
| DreamShaper XL Lightning | ComfyUI `models/checkpoints/` | ~6.5 ГБ | **OpenRAIL++** | Доступен как SDXL-чекпоинт, в бенчмарке не участвовал |
| Fooocus inpaint (`inpaint_v26.fooocus.patch`, `fooocus_inpaint_head.pth`) | ComfyUI `models/inpaint/` | ~1.5 ГБ | **OpenRAIL** (`lllyasviel/fooocus_inpaint`) | Проверялся как альтернатива для SDXL; хуже LaMa, в рекомендации не входит |
| FLUX.1 Fill dev | не скачан | 7–12+ ГБ | **non-commercial** (FLUX.1 [dev] Non-Commercial License) | Не проверен; адаптер не поддерживает FLUX-граф |
| YOLO-World v2 (`yolov8s-worldv2.pt` → ONNX) | `models/billboard-yolov8s-worldv2.onnx` (в git не хранится; экспорт `scripts/export_detector.py`); исходные веса — в `albion-photobase` | 47.8 МиБ (50 087 762 байт) | **AGPL-3.0** (Ultralytics; для проприетарного продукта — коммерческая лицензия Ultralytics) | Проверен на CPU через OpenCV DNN, **рекомендован** для 4.3; `ultralytics`/`torch` в основном venv для него не нужны |

Примечания к лицензиям:
- Apache 2.0 (LaMa/OpenCV) допускает коммерческое использование и модификацию;
  для поставки достаточно сохранить уведомление о лицензии.
- OpenRAIL++-M / OpenRAIL-M разрешают коммерческое использование с ограничениями
  (use-based restrictions) и требуют передавать ограничения получателям.
- MAT и FLUX.1 Fill dev нельзя использовать в коммерческом продукте без
  отдельной лицензии от правообладателя; `comfyui-inpaint-nodes` (GPL-3.0)
  распространяется отдельно от сервиса и не входит в образ по умолчанию.
- Веса SDXL-Inpaint и Juggernaut в репозиторий **не коммитятся** — только
  имена файлов и инструкции по установке.

## 3. Методика бенчмарка

`scripts/check_models.py`:
- **3 сцены** (`docs/assets/models37/{sky,foliage,building}.jpg`, 768×512):
  ветка на небе, провод на листве, провод/ветка на кирпичном фасаде.
  Чистые сцены сгенерированы Juggernaut XL v8 (16 шагов, ~30 с каждая).
- **Окклюдеры** (тонкие ветки/провода) рисуются детерминированно поверх
  чистых сцен; ground truth — чистый оригинал.
- **Метрики** считаются только внутри маски удаления: PSNR (дБ) и SSIM
  (grayscale, окно 11×11, σ=1.5).
- **Движки:**
  - `opencv` — Telea, локально;
  - `lama` — `simple-lama-inpainting`, CUDA;
  - `mat` — `INPAINT_LoadInpaintModel` + `INPAINT_InpaintWithModel`, ComfyUI;
  - `sdxl` — адаптер `server.comfy.ComfyUI`, шаблон `sdxl-inpaint`
    (`sd_xl_base_1.0_inpainting_0.1.safetensors`, `InpaintModelConditioning`,
    `resolution=1024`, `grow_mask_by=16`, 20 шагов, `cfg=7.0`,
    `dpmpp_2m/karras`, `denoise=1.0`, seed 42).
- **Композит:** результат накладывается на исходник по исходной маске
  пользователя; пиксели вне маски не меняются.

### 3.1. Результаты на 3 сценах (768×512)

| Сцена | Движок | PSNR, дБ | SSIM | Время, мс |
|---|---|---:|---:|---:|
| Ветка на небе (`sky`) | opencv | 23.72 | 0.7843 | 14 |
| | lama | **27.08** | 0.8512 | 1344 |
| | mat | 26.88 | **0.8531** | 1047 |
| | sdxl | 18.88 | 0.6470 | 26134 |
| Провод на листве (`foliage`) | opencv | 17.49 | 0.6516 | 25 |
| | lama | **22.44** | **0.8012** | 945 |
| | mat | 20.25 | 0.7414 | 852 |
| | sdxl | 14.22 | 0.4736 | 26129 |
| Провод и ветка на фасаде (`building`) | opencv | 18.54 | 0.5020 | 19 |
| | lama | **22.85** | **0.6871** | 148 |
| | mat | 21.10 | 0.6214 | 853 |
| | sdxl | 17.77 | 0.4602 | 29139 |
| **Среднее** | opencv | 19.91 | 0.6459 | 19 |
| | **lama** | **24.12** | **0.7798** | 813 |
| | mat | 22.74 | 0.7386 | 917 |
| | sdxl | 16.96 | 0.5269 | 27134 |

Выводы:
- **LaMa — лучший баланс качества и скорости** для удаления тонких объектов:
  +4.2 дБ PSNR и +0.13 SSIM к OpenCV, в ~30 раз быстрее SDXL-Inpaint.
- MAT близок к LaMa на небе, но слабее на листве/фасаде и имеет
  non-commercial лицензию.
- SDXL-Inpaint на тонких объектах проигрывает LaMa: генеративная модель
  «придумывает» текстуру вместо точного восстановления, а маска тоньше
  латента (1/8 кадра) требует расширения (`grow_mask_by=16`). Он остаётся
  полезен для крупных областей и сценариев с промтом.
- OpenCV годится как быстрый fallback без GPU/весов.

Монтаж сравнения: [`docs/assets/models37/comparison.jpg`](assets/models37/comparison.jpg)
(строки — сцены, столбцы — оригинал/окклюдер/движки). Сырой отчёт:
[`docs/assets/models37/report.json`](assets/models37/report.json).

### 3.2. Кадр 12 Мп (4000×3000) через API

`--big`: загрузка сцены `sky`, маска в нативном разрешении, задача
`POST /api/v1/s/{sid}/jobs/inpaint-prompt` (ComfyUI, прескейл до 1024,
композит по маске) и LaMa.

| Движок | Результат | Время | PSNR | SSIM | Вне маски без изменений |
|---|---|---:|---:|---:|---|
| sdxl (через API) | 4000×3000 | 32.0 с (job 30.9 с) | 18.68 | 0.9004 | да |
| lama | 4000×3000 | 1.2 с | 38.47 | 0.9835 | да |

Проверено: результат сохраняет полное разрешение 4000×3000, пиксели вне
маски (с учётом `dilate_mask(mask, 2)`, который сервер применяет при
композите) идентичны исходнику, задача проходит через общую GPU-очередь.

## 4. Пресеты и настройка

- **LaMa (по умолчанию для маски):** `engine=lama`; веса — `python scripts/download_models.py`
  (поддерживает докачку, кладёт в `LAMA_WEIGHTS` или
  `~/.cache/torch/hub/checkpoints/big-lama.pt`). Статус — `GET /api/v1/caps`
  (`lama`, `lama_installed`, `lama_weights`).
- **OpenCV:** `engine=opencv`; fallback, если LaMa не установлена/нет весов.
- **SDXL-Inpaint:** в ComfyUI положить
  `sd_xl_base_1.0_inpainting_0.1.safetensors` в `models/checkpoints/` и задать
  `COMFYUI_WORKFLOW=sdxl-inpaint`. Шаблон
  `server/workflows/sdxl-inpaint.json`:
  `checkpoint=sd_xl_base_1.0_inpainting_0.1.safetensors`, `inpaint_model=true`,
  `resolution=1024`, `grow_mask_by=16`, `sampler=dpmpp_2m`,
  `scheduler=karras`, `cfg=7.0`, `denoise_default=1.0`.
  Адаптер сам выберет рекомендованный чекпоинт из списка ComfyUI; если его
  нет — возьмёт первый доступный checkpoint (для `inpaint_model` это может
  дать плохой результат, поэтому лучше установить нужные веса или явно
  задать `COMFYUI_CHECKPOINT`).
- **MAT:** установить custom nodes `comfyui-inpaint-nodes`, положить
  `MAT_Places512_G_fp16.safetensors` в `ComfyUI/models/inpaint/`; использовать
  только если non-commercial/research лицензия допустима.

## 5. Воспроизведение

```bash
# 1. Веса LaMa (с докачкой)
python scripts/download_models.py

# 2. Полный бенчмарк (ComfyUI запущен; LaMa установлена)
python scripts/check_models.py --out /tmp/opencode/models37-out

# 3. Только OpenCV/LaMa (без ComfyUI)
python scripts/check_models.py --engines opencv,lama --out /tmp/opencode/models37-out

# 4. Проверка кадра 12 Мп через API + LaMa
python scripts/check_models.py --engines opencv,lama,mat --big --out /tmp/opencode/models37-big
```

Переменные окружения для `--big`/ComfyUI: `COMFYUI_URL` (по умолчанию
`http://127.0.0.1:8188`), `COMFYUI_WORKFLOW=sdxl-inpaint`. Без GPU/ComfyUI
скрипт пропускает недоступные движки и печатает причину в `report.json`.

## 6. Ограничения

- Метрики PSNR/SSIM оценивают близость к чистому оригиналу и штрафуют
  генеративные модели за иную, но визуально правдоподобную текстуру; для
  крупных дыр и творческих задач смотрите `comparison.jpg` и слепую оценку.
- Бенчмарк синтетический (3 сцены, нарисованные окклюдеры), а не реальные
  фото заказчика; перед пилотом стоит прогнать его на 5–10 реальных кадрах.
- SDXL-Inpaint и FLUX требуют значительно больше VRAM/времени, чем LaMa;
  на 12 Мп SDXL работает с прескейлом до 1024 и возвращает результат
  композитом по маске.
- FLUX.1 Fill dev не проверен и не поддерживается текущим адаптером
  (нужен отдельный FLUX-граф и загрузка UNET/CLIP/T5/VAE).
- Пресеты зафиксированы для RTX 3060 12 ГБ и ComfyUI 0.32; на других
  GPU/версиях время и качество могут отличаться.

## 7. Автопоиск щита (этап 4.3): YOLO-World ONNX, LaMa на кропах и сравнение с `albion-photobase`

### 7.1. Механизм: что именно «детектит» и чем тут LaMa

**Короткий ответ:** LaMa («llama») **не детектор** — это inpainter: она
заполняет пиксели по уже готовой маске и не ищет щит и не возвращает
bbox/четырёхугольник. В `albion-photobase` щит находит **YOLO-World v2**
(`ultralytics` + CUDA/torch), а LaMa там (и у нас в этапе 3) используется
только для удаления объектов по маске. В `albion-shop` для 4.3 взята та же
модель YOLO-World v2 с тремя zero-shot классами, но экспортированная в
**ONNX** и запускаемая через `cv2.dnn` на CPU — без `torch`/`ultralytics` в
рабочем окружении.

| Аспект | `albion-photobase` (`app/billboard/detector.py`) | `albion-shop` 4.3 (`server/detect.py`) |
|---|---|---|
| Модель / классы | YOLO-World v2 `yolov8s-worldv2.pt`, классы `billboard`, `digital billboard screen`, `advertising screen` | тот же YOLO-World v2 → ONNX `(1, 3, 640, 640)`, те же 3 класса |
| Инференс | `ultralytics` YOLOWorld, GPU CUDA | OpenCV DNN, CPU, вход letterbox 640×640, `blobFromImage` (1/255, swapRB) |
| Порог / дедуп | `conf=0.4`, IoU-дедуп 0.6 | `conf=0.4` (`STUDIO_SHIELD_CONF`), NMS IoU 0.45 |
| Выбор регионов | крупнейший + сравнимые (порог площади 0.35), до 2 регионов; bbox расширяется padding 2% | крупнейший + сравнимые (порог площади 0.12), до 3 кандидатов; вложенные боксы отбрасываются |
| Уточнение геометрии | bbox (без четырёхугольника) | bbox → `refine_quad` по прямым сторонам (LSD + fitLine по 4 сторонам, проверка выпуклости/площади/выхода за bbox), fallback — углы bbox |
| Нет модели / сложное фото | — | контурный fallback `classic` (Canny/LSD/полигоны), рассчитан на чистые сцены и синтетику |
| Зависимости | torch + ultralytics + CUDA | только `opencv-python-headless` и NumPy; веса ONNX — отдельный файл |
| Модель в git | `data/models/yolov8s-worldv2.pt` вне репо | `models/billboard-yolov8s-worldv2.onnx` в `.gitignore`; sha256 `24dd6400b5c431e8bf6ca6bcec5b4e3e4df76feb337609c18666a0cc8f4ebb88` |

Экспорт: `scripts/export_detector.py` (запускать в окружении с `ultralytics`,
например в venv `albion-photobase`). Сервер при старте не грузит модель в
память: `/api/v1/caps` только проверяет наличие файла, первая загрузка
`cv2.dnn.readNetFromONNX` происходит при первом запросе `detect-shield`.

**Лицензия:** код и предобученные веса Ultralytics YOLO-World распространяются
под **AGPL-3.0**; ONNX-экспорт — производная весов. Для проприетарного
продукта без AGPL-обязательств нужна коммерческая лицензия Ultralytics.
Файл весов в репозиторий не коммитится. `ultralytics` в `requirements.txt`
не входит.

### 7.2. Метрики детектора и скорость

Замеры: `scripts/eval_detector.py` на RTX 3060 / CPU (у ONNX-детектора —
CPU, 4 потока OpenCV), без прогрева в статистике (прогрев указан отдельно).

| Набор | Движок | Найдено | hit@0.5 | hit@0.75 | mean IoU | median IoU | Время median / mean / p95, мс | Прогрев, мс |
|---|---|---:|---:|---:|---:|---:|---|---:|
| `billboard_v1` val, 100 из 1444 | `ml-onnx` | 100/100 | 1.000 | 1.000 | 0.9288 | 0.9278 | 168.5 / 173.7 / 220.2 (min 142, max 266) | 253 |
| `billboard_v1` val, те же 100 | `classic` | 74/100 | 0.070 | 0.030 | 0.0703 | 0.000 | 12.0 / 12.7 / 17.0 | — |
| `/media/alexice/TEST/новаябазафото`, 30 случайных (`--shuffle --seed 7`) | `ml-onnx` | 26/30 (86.7%) | — | — | — | — | 169.5 / 172.2 / 233.5 (min 132, max 249) | 238 |
| `billboard_v1` val, все 1444 | `albion-photobase` YOLO-World GPU | 1444/1444 | 0.9972 | — | 0.9972 | — | 48.1 / 50.7 (min 8.2, max 165.6) | 4369 (загрузка + первый кадр) |

Оговорка про IoU: разметка `billboard_v1` сгенерирована самим
`albion-photobase` (это bbox детектора с padding 2%), поэтому фотобазовый
детектор на ней даёт IoU ≈ 1.0. Наш ONNX-детектор отдаёт bbox без padding
(углы рамки), отсюда mean IoU 0.929 ≈ 1 / 1.0816. Для пользовательского
сценария важнее hit@0.5 = 100% и ручная доводка углов; на новой базе 26 из 30
случайных реальных фото детектор нашёл щит, 4 пропуска (13.3%) — повод для
ручного выставления углов, повторного нажатия «Найти щит» или дообучения в следующих версиях.

Замер `albion-photobase` отдельно по стадиям (первые 20 val-фото 3.5–6K px):
`detect_billboards` median **48.3 мс**; внутри обёртки прескейл исходника до
`max_side=1920` на CPU занимает **~40 мс**, а чистый `model.predict` на GPU —
**8.0–8.3 мс** (на прескейле и на полном кадре). То есть на GPU YOLO-World
инференсит в ~20 раз быстрее нашего CPU ONNX (~8 мс против ~170 мс), но
обёртка photobase тратит основное время на CPU-ресайз; итоговая разница
«под ключ» ~3.5× (48 мс против 170 мс) при наличии CUDA/torch/ultralytics.
Наш путь выигрывает переносимостью: ~170 мс на CPU, без GPU и без тяжёлых
зависимостей.

Проверка на живом сервере (systemd, порт 8015, реальное фото
`январь/14,01/Стачки Вагулевского правый А (9).JPG`, 3552×2664, контейнер
MPO): загрузка 2.3 с (12 Мп MPO нормализован в `source.png`), `POST
/detect-shield` — **426 мс** wall / **241 мс** server, score 0.812,
`digital billboard screen`, 1 кандидат; `compose` — 95 мс; экспорт PNG
(13.3 МБ) — 42 мс. `GET /api/v1/caps` показывает `shield.active = "ml-onnx"`,
`lama = true`, `cuda = true`.

### 7.3. LaMa на кропах щитов

`scripts/bench_lama_crops.py`: 20 кропов крупнейшего щита из
`billboard_v1` val по GT-bbox с padding 2%, маска — прямоугольник в центре
кропа (inpaint-задача, **не детекция**). RTX 3060, CUDA, `big-lama.pt`.

| Устройство | Сторона кропа | Загрузка модели, мс | median, мс | mean, мс | p95, мс | min–max, мс | Первый (прогрев), мс |
|---|---|---:|---:|---:|---:|---|---:|
| CUDA RTX 3060 | 512 | 800 | **55.8** | 233.9 | 999.2 | 46–1122 | 1121.6 |
| CUDA RTX 3060 | 768 | 800 | **121.3** | 136.2 | 209.6 | 107–238 | 163.4 |
| CPU (5 кропов) | 512 | 365 | **991.0** | 1026.0 | 1404.4 | 723–1449 | 1449.4 |

Выводы:
- LaMa на GPU обрабатывает кроп щита за ~56 мс (512 px) или ~121 мс
  (768 px) после прогрева; на CPU — ~1 с. Это не «время детекции»: чтобы
  применить LaMa, щит уже должен быть найден и вырезан, а маска задана.
- Если сравнивать именно стоимость «модели на кропе»: GPU LaMa 512 px
  (56 мс) сопоставима с обёрткой photobase (48 мс), но не является
  детектором; CPU LaMa (~1 с) заметно медленнее нашего ONNX-детектора
  (~170 мс на всё фото). Поэтому в 4.3 LaMa не используется для поиска.
- Живой запрос `POST /inpaint` с `engine=lama` на фото 3552×2664 через
  сервер (`.venv` с GPU-профилем torch 2.13.0+cu130 и
  `simple-lama-inpainting`) прошёл за 2230 мс server-side (первый запрос,
  включает загрузку весов/инициализацию CUDA); последующие запросы в
  пределах сессии идут без этой загрузки.

### 7.4. Воспроизведение

```bash
# 1. Экспорт ONNX (в окружении с ultralytics, например venv albion-photobase)
/home/alexice/projects/albion-photobase/.venv/bin/python scripts/export_detector.py \
  --weights /home/alexice/projects/albion-photobase/data/models/yolov8s-worldv2.pt

# 2. Качество/скорость детектора на val (сравнение с classic)
.venv/bin/python scripts/eval_detector.py \
  --images /home/alexice/projects/albion-photobase/data/yolo/billboard_v1 \
  --limit 100 --compare-classic --json /tmp/opencode/detector-val.json

# 3. Случайная выборка из новой базы реальных фото
.venv/bin/python scripts/eval_detector.py \
  --images /media/alexice/TEST/новаябазафото \
  --limit 30 --shuffle --seed 7 --json /tmp/opencode/detector-newbase.json

# 4. LaMa на GT-кропах щитов (CUDA/CPU)
.venv/bin/python scripts/bench_lama_crops.py \
  --limit 20 --max-sides 512,768 --device cuda --json /tmp/opencode/lama-crops.json
.venv/bin/python scripts/bench_lama_crops.py \
  --limit 5 --max-sides 512 --device cpu --json /tmp/opencode/lama-crops-cpu.json
```

### 7.5. Ограничения 4.3

- ONNX-детектор — zero-shot YOLO-World на 3 классах; он не дообучался на
  локальной «новой базе фото». На 30 случайных фото найдено 26 (86.7%),
  четыре пропуска; ложные кандидаты/несколько вывесок возможны — UI даёт до
  3 кандидатов (повторное нажатие «Найти щит» перебирает их) и ручную
  доводку углов.
- `classic`-детектор — только fallback для чистых сцен/синтетики и тестов
  без весов; на реальных городских фото его точность низкая (hit@0.5 7% на
  val), поэтому в проде нужен ONNX-файл.
- Уточнение `refine_quad` по LSD повышает точность сторон на выраженных
  рамках, но при слабых/зашумлённых границах возвращает углы bbox.
- Инференс ONNX в одном процессе сериализуется внутренним lock
  (`_infer_lock`); `STUDIO_SHIELD_CONCURRENCY` ограничивает число
  одновременных HTTP-запросов. Модель занимает ~50 МБ на диске и не входит
  в git.
- Лицензия модели — AGPL-3.0 (см. 7.1); перед коммерческой поставкой нужно
  либо соблюдать AGPL, либо получить коммерческую лицензию Ultralytics,
  либо заменить веса на разрешённые.
- `classic`-детектор используется как детерминированный fallback и в e2e на
  синтетическом прямоугольном щите; на реальных фото его нельзя считать
  заменой ML-модели (hit@0.5 7% на val).
- В `billboard_v1` метки — автогенерация `albion-photobase` с padding 2%,
  поэтому метрика IoU на нём смещена в пользу фотобазового детектора; для
  честной оценки качества геометрии нужна ручная разметка углов на реальных
  фото (можно совместить с 4.8).
