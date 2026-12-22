"""Реестр воркфлоу-шаблонов ComfyUI.

Шаблон — JSON-файл в `server/workflows/` (каталог настраивается
`COMFYUI_WORKFLOWS_DIR`), описывающий параметры графа, а не сам граф:
`resolution` (прескейл кадра под модель), `grow_mask_by` (для обычных
моделей — параметр `VAEEncodeForInpaint`, для `inpaint_model` — расширение
маски в Python до разрешения модели), `sampler`, `scheduler`, `cfg`,
`denoise_default`, а также `checkpoint` (рекомендуемые веса) и
`inpaint_model` (использовать `InpaintModelConditioning` для
inpaint-чекпоинтов вроде SDXL-Inpaint). Граф собирается в `comfy.py`, поэтому
новый шаблон под другую модель — это новый JSON без правки кода.

Активный шаблон выбирается `COMFYUI_WORKFLOW` (по умолчанию `default`);
неизвестное имя безопасно падает на `default`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Workflow:
    name: str = "default"
    resolution: int | None = None
    grow_mask_by: int = 8
    sampler: str = "dpmpp_2m"
    scheduler: str = "karras"
    cfg: float = 7.0
    denoise_default: float = 0.85
    checkpoint: str = ""
    inpaint_model: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, fallback_name: str) -> Workflow:
        return cls(
            name=str(data.get("name") or fallback_name),
            resolution=int(data["resolution"]) if data.get("resolution") else None,
            grow_mask_by=int(data.get("grow_mask_by", 8)),
            sampler=str(data.get("sampler", "dpmpp_2m")),
            scheduler=str(data.get("scheduler", "karras")),
            cfg=float(data.get("cfg", 7.0)),
            denoise_default=float(data.get("denoise_default", 0.85)),
            checkpoint=str(data.get("checkpoint") or ""),
            inpaint_model=bool(data.get("inpaint_model", False)),
        )


DEFAULT = Workflow()


def load_registry(directory: Path) -> dict[str, Workflow]:
    registry: dict[str, Workflow] = {"default": DEFAULT}
    directory = Path(directory)
    if not directory.is_dir():
        return registry
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("ожидается JSON-объект")
            wf = Workflow.from_dict(data, fallback_name=path.stem)
            registry[wf.name] = wf
        except Exception:
            log.warning("Пропущен некорректный шаблон воркфлоу %s", path, exc_info=True)
    return registry


def get(name: str, registry: dict[str, Workflow] | None = None) -> Workflow:
    reg = registry or {"default": DEFAULT}
    return reg.get(name) or reg.get("default") or DEFAULT


def describe(registry: dict[str, Workflow]) -> list[dict[str, Any]]:
    return [
        {
            "name": w.name,
            "resolution": w.resolution,
            "grow_mask_by": w.grow_mask_by,
            "sampler": w.sampler,
            "scheduler": w.scheduler,
            "cfg": w.cfg,
            "denoise_default": w.denoise_default,
            "checkpoint": w.checkpoint,
            "inpaint_model": w.inpaint_model,
        }
        for w in registry.values()
    ]
