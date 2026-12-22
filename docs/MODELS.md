# Модели удаления объектов и лицензии (этап 3.7)

> Проверка выполнена 22.12.2026 на реальной машине: **NVIDIA RTX 3060 12 ГБ**,
> CUDA (torch 2.13.0+cu130), ComfyUI 0.32 (`http://127.0.0.1:8188`),
> Python 3.12. Все замеры — из `scripts/check_models.py`; сырые результаты и
> монтаж «до/после» лежат в [`docs/assets/models37/`](assets/models37/).

## 1. Итоговая рекомендация

| Задача | Рекомендуемый движок | Почему |
|---|---|---|
| Удалить тонкие объекты по маске (ветки, провода, мусор) | **LaMa** (`lama`) | Лучшее качество на всех 3 сценах (PSNR 24.12 дБ, SSIM 0.78), ~0.8 с на кадр 768×512 и 1.2 с на 12 Мп, Apache 2.0, работает без ComfyUI |
| Нет GPU / пакета LaMa | **OpenCV Telea** (`opencv`) | Fallback по умолчанию: ~20 мс, без весов, но заметно грубее (PSNR 19.91 дБ, SSIM 0.65) |
| Нужен генеративный inpaint с промтом (крупные дыры, замена фона) | **SDXL-Inpaint 0.1** (`COMFYUI_WORKFLOW=sdxl-inpaint`) | Официальный inpaint-чекпоинт, OpenRAIL++-M, ~27 с на 768×512; **не рекомендуется для тонких объектов** — уступает LaMa по PSNR/SSIM |
| Альтернатива LaMa в ComfyUI | **MAT** (`mat`, `comfyui-inpaint-nodes`) | Качество между OpenCV и LaMa, ~0.9 с; но лицензия **только research / non-commercial** |
| Перерисовать кадр целиком без маски | любой SDXL-чекпоинт (`default`) | Штатный режим текстового промта; для удаления по маске не используется |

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
