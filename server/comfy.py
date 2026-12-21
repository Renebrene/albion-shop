from __future__ import annotations

import asyncio
import os
import time
import uuid

import httpx

URL = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
MODEL_ENV = os.environ.get("COMFYUI_CHECKPOINT", "")
NEGATIVE = os.environ.get(
    "COMFYUI_NEGATIVE", "blurry, low quality, artifacts, watermark, text, distorted"
)
CLIENT_ID = str(uuid.uuid4())
_CACHE = {"alive": None, "ts": 0.0, "model": None}


async def alive(force: bool = False) -> bool:
    if not force and _CACHE["alive"] is not None and time.time() - _CACHE["ts"] < 10:
        return _CACHE["alive"]
    ok = False
    try:
        async with httpx.AsyncClient(timeout=2.0) as c:
            r = await c.get(URL + "/system_stats")
            ok = r.status_code == 200
    except Exception:
        ok = False
    _CACHE.update(alive=ok, ts=time.time())
    return ok


async def pick_model() -> str:
    if MODEL_ENV:
        return MODEL_ENV
    if _CACHE["model"]:
        return _CACHE["model"]
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.get(URL + "/object_info/CheckpointLoaderSimple")
        r.raise_for_status()
        choices = r.json()["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
    if not choices:
        raise RuntimeError("В ComfyUI не найдено ни одного checkpoint")
    _CACHE["model"] = choices[0]
    return choices[0]


async def _upload(c: httpx.AsyncClient, name: str, png: bytes) -> str:
    r = await c.post(
        URL + "/upload/image",
        files={"image": (name, png, "image/png")},
        data={"overwrite": "true"},
    )
    r.raise_for_status()
    j = r.json()
    return f'{j["subfolder"]}/{j["name"]}' if j.get("subfolder") else j["name"]


async def generate(base_png: bytes, mask_png: bytes | None, prompt: str,
                   steps: int, denoise: float, seed: int, timeout: float = 240.0) -> bytes:
    model = await pick_model()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=90.0)) as c:
        src_name = await _upload(c, "shield_src.png", base_png)
        wf = {
            "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
            "2": {"class_type": "LoadImage", "inputs": {"image": src_name}},
            "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": NEGATIVE, "clip": ["1", 1]}},
            "7": {"class_type": "KSampler", "inputs": {
                "model": ["1", 0], "positive": ["4", 0], "negative": ["5", 0],
                "latent_image": ["6", 0], "seed": int(seed), "steps": int(steps),
                "cfg": 7.0, "sampler_name": "dpmpp_2m", "scheduler": "karras",
                "denoise": float(denoise)}},
            "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["1", 2]}},
            "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": "shield_studio"}},
        }
        if mask_png:
            mask_name = await _upload(c, "shield_mask.png", mask_png)
            wf["3"] = {"class_type": "LoadImageMask", "inputs": {"image": mask_name, "channel": "red"}}
            wf["6"] = {"class_type": "VAEEncodeForInpaint", "inputs": {
                "pixels": ["2", 0], "vae": ["1", 2], "mask": ["3", 0], "grow_mask_by": 8}}
        else:
            wf["6"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["2", 0], "vae": ["1", 2]}}

        r = await c.post(URL + "/prompt", json={"prompt": wf, "client_id": CLIENT_ID})
        j = r.json()
        if r.status_code != 200 or "prompt_id" not in j:
            raise RuntimeError(f"ComfyUI отклонил задачу: {j.get('error', r.status_code)}")
        pid = j["prompt_id"]

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            h = (await c.get(URL + f"/history/{pid}")).json()
            if pid not in h:
                continue
            entry = h[pid]
            if entry.get("status", {}).get("status_str") == "error":
                raise RuntimeError("ComfyUI сообщил об ошибке генерации (проверьте лог ComfyUI)")
            for node_out in entry.get("outputs", {}).values():
                for img in node_out.get("images", []):
                    if img.get("type") == "output":
                        v = await c.get(URL + "/view", params={
                            "filename": img["filename"],
                            "subfolder": img.get("subfolder", ""),
                            "type": "output"})
                        v.raise_for_status()
                        return v.content
        raise TimeoutError(f"ComfyUI не завершил генерацию за {int(timeout)} с")
