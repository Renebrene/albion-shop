"""HTTP-клиент ComfyUI.

Экземпляр создаётся фабрикой приложения (create_app) со своими настройками,
поэтому параметры (URL, модель, таймаут, конкурентность) не глобальны.
Каждая генерация получает уникальные имена входных файлов и префикс выхода,
а число одновременных генераций ограничено семафором (GPU-слот).
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
import uuid
from typing import Any

import cv2
import httpx
import numpy as np
from PIL import Image

from .config import DEFAULT_NEGATIVE
from .workflows import Workflow

log = logging.getLogger(__name__)

# Интервал опроса /history (в тестах подменяется на минимальный).
POLL_INTERVAL = 1.0


class ComfyUI:
    def __init__(
        self,
        *,
        url: str,
        checkpoint: str = "",
        negative: str = DEFAULT_NEGATIVE,
        timeout: float = 240.0,
        concurrency: int = 1,
        workflow: Workflow | None = None,
        workflows: dict[str, Workflow] | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.checkpoint = checkpoint
        self.negative = negative
        self.timeout = float(timeout)
        self.client_id = str(uuid.uuid4())
        self.workflow = workflow or Workflow()
        self.workflows = workflows or {"default": self.workflow}
        self._cache: dict[str, Any] = {"alive": None, "ts": 0.0, "model": None}
        self._sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def alive(self, force: bool = False) -> bool:
        if not force and self._cache["alive"] is not None and time.time() - self._cache["ts"] < 10:
            return bool(self._cache["alive"])
        ok = False
        try:
            async with httpx.AsyncClient(timeout=2.0) as c:
                r = await c.get(self.url + "/system_stats")
                ok = r.status_code == 200
        except Exception:
            ok = False
        self._cache.update(alive=ok, ts=time.time())
        return ok

    async def pick_model(self) -> str:
        if self.checkpoint:
            return self.checkpoint
        if self._cache["model"]:
            return str(self._cache["model"])
        async with httpx.AsyncClient(timeout=8.0) as c:
            r = await c.get(self.url + "/object_info/CheckpointLoaderSimple")
            r.raise_for_status()
            data = r.json()
            choices = data["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        if not choices:
            raise RuntimeError("В ComfyUI не найдено ни одного checkpoint")
        # Шаблон может рекомендовать свои веса (например, SDXL-Inpaint);
        # если их нет в ComfyUI — берём первый доступный checkpoint.
        preferred = self.workflow.checkpoint
        model = preferred if preferred and preferred in choices else str(choices[0])
        self._cache["model"] = model
        return model

    async def _upload(self, c: httpx.AsyncClient, name: str, png: bytes) -> str:
        r = await c.post(
            self.url + "/upload/image",
            files={"image": (name, png, "image/png")},
            data={"overwrite": "false"},
        )
        r.raise_for_status()
        j = r.json()
        return f"{j['subfolder']}/{j['name']}" if j.get("subfolder") else str(j["name"])

    @staticmethod
    def _grow_mask(mask_png: bytes, radius: int) -> bytes:
        """Расширяет маску на radius px (в разрешении модели).

        Нужно inpaint-чекпоинтам (SDXL-Inpaint): тонкий провод/ветка тоньше
        одного латента (1/8 кадра), и без расширения модель почти не видит
        маску — получается серый след. Композит на сервере всё равно идёт по
        исходной маске пользователя.
        """
        if radius <= 0:
            return mask_png
        arr = cv2.imdecode(np.frombuffer(mask_png, np.uint8), cv2.IMREAD_GRAYSCALE)
        if arr is None:
            return mask_png
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
        grown = cv2.dilate(arr, kernel)
        ok, buf = cv2.imencode(".png", grown)
        return buf.tobytes() if ok else mask_png

    @staticmethod
    def _prescale(png: bytes, resolution: int, resample: Image.Resampling) -> bytes:
        """Уменьшает кадр под модель (resolution — максимальная сторона)."""
        img = Image.open(io.BytesIO(png))
        w, h = img.size
        k = resolution / max(w, h)
        if k >= 1:
            return png
        size = (max(1, round(w * k)), max(1, round(h * k)))
        out = img.resize(size, resample)
        buf = io.BytesIO()
        out.save(buf, "PNG")
        return buf.getvalue()

    async def _delete_history(self, c: httpx.AsyncClient, prompt_id: str) -> None:
        """Удаляет запись и выходные файлы SaveImage из истории ComfyUI."""
        try:
            await c.post(self.url + "/history", json={"delete": [prompt_id]})
        except Exception:
            log.debug("Не удалось очистить историю ComfyUI для %s", prompt_id, exc_info=True)

    async def generate(
        self,
        base_png: bytes,
        mask_png: bytes | None,
        prompt: str,
        steps: int,
        denoise: float,
        seed: int,
        timeout: float | None = None,
    ) -> bytes:
        # Семафор ограничивает число одновременных GPU-задач; разные клиенты
        # встают в очередь, а не перезаписывают входы/выходы друг друга.
        async with self._sem:
            return await self._generate(
                base_png, mask_png, prompt, steps, denoise, seed, timeout or self.timeout
            )

    async def _generate(
        self,
        base_png: bytes,
        mask_png: bytes | None,
        prompt: str,
        steps: int,
        denoise: float,
        seed: int,
        timeout: float,
    ) -> bytes:
        model = await self.pick_model()
        wf_cfg = self.workflow
        token = uuid.uuid4().hex
        if wf_cfg.resolution:
            # Модель работает в своём разрешении; результат клиент вернёт к базе.
            base_png = self._prescale(base_png, wf_cfg.resolution, Image.Resampling.LANCZOS)
            if mask_png:
                mask_png = self._prescale(mask_png, wf_cfg.resolution, Image.Resampling.BILINEAR)
        if mask_png and wf_cfg.inpaint_model and wf_cfg.grow_mask_by > 0:
            mask_png = self._grow_mask(mask_png, int(wf_cfg.grow_mask_by))
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=90.0)) as c:
            src_name = await self._upload(c, f"shield_src_{token}.png", base_png)
            wf: dict[str, Any] = {
                "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
                "2": {"class_type": "LoadImage", "inputs": {"image": src_name}},
                "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
                "5": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": self.negative, "clip": ["1", 1]},
                },
                "7": {
                    "class_type": "KSampler",
                    "inputs": {
                        "model": ["1", 0],
                        "positive": ["4", 0],
                        "negative": ["5", 0],
                        "latent_image": ["6", 0],
                        "seed": int(seed),
                        "steps": int(steps),
                        "cfg": float(wf_cfg.cfg),
                        "sampler_name": wf_cfg.sampler,
                        "scheduler": wf_cfg.scheduler,
                        "denoise": float(denoise),
                    },
                },
                "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["1", 2]}},
                "9": {
                    "class_type": "SaveImage",
                    "inputs": {"images": ["8", 0], "filename_prefix": f"shield_studio_{token}"},
                },
            }
            if mask_png:
                mask_name = await self._upload(c, f"shield_mask_{token}.png", mask_png)
                wf["3"] = {
                    "class_type": "LoadImageMask",
                    "inputs": {"image": mask_name, "channel": "red"},
                }
                if wf_cfg.inpaint_model:
                    # Inpaint-чекпоинт (SDXL-Inpaint и т.п.) ждёт на вход 9
                    # каналов: латент, маску и замаскированное изображение.
                    wf["6"] = {
                        "class_type": "InpaintModelConditioning",
                        "inputs": {
                            "positive": ["4", 0],
                            "negative": ["5", 0],
                            "vae": ["1", 2],
                            "pixels": ["2", 0],
                            "mask": ["3", 0],
                            "noise_mask": True,
                        },
                    }
                    wf["7"]["inputs"]["positive"] = ["6", 0]
                    wf["7"]["inputs"]["negative"] = ["6", 1]
                    wf["7"]["inputs"]["latent_image"] = ["6", 2]
                else:
                    wf["6"] = {
                        "class_type": "VAEEncodeForInpaint",
                        "inputs": {
                            "pixels": ["2", 0],
                            "vae": ["1", 2],
                            "mask": ["3", 0],
                            "grow_mask_by": int(wf_cfg.grow_mask_by),
                        },
                    }
            else:
                wf["6"] = {
                    "class_type": "VAEEncode",
                    "inputs": {"pixels": ["2", 0], "vae": ["1", 2]},
                }

            pid: str | None = None
            try:
                r = await c.post(
                    self.url + "/prompt", json={"prompt": wf, "client_id": self.client_id}
                )
                j = r.json()
                if r.status_code != 200 or "prompt_id" not in j:
                    raise RuntimeError(f"ComfyUI отклонил задачу: {j.get('error', r.status_code)}")
                pid = str(j["prompt_id"])

                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    await asyncio.sleep(POLL_INTERVAL)
                    h = (await c.get(self.url + f"/history/{pid}")).json()
                    if pid not in h:
                        continue
                    entry = h[pid]
                    if entry.get("status", {}).get("status_str") == "error":
                        raise RuntimeError(
                            "ComfyUI сообщил об ошибке генерации (проверьте лог ComfyUI)"
                        )
                    for node_out in entry.get("outputs", {}).values():
                        for img in node_out.get("images", []):
                            if img.get("type") == "output":
                                v = await c.get(
                                    self.url + "/view",
                                    params={
                                        "filename": img["filename"],
                                        "subfolder": img.get("subfolder", ""),
                                        "type": "output",
                                    },
                                )
                                v.raise_for_status()
                                return v.content
                raise TimeoutError(f"ComfyUI не завершил генерацию за {int(timeout)} с")
            finally:
                if pid:
                    await self._delete_history(c, pid)
