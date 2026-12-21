"""Провайдеры удаления объектов (inpaint) с единым интерфейсом.

`InpaintProvider` описывает движок, который умеет удалять содержимое по
маске и сообщать, чем он реально отработал. Реестр используется API
(`/caps` показывает доступность) и маршрутом inpaint, поэтому новый движок
(например, внешний IOPaint) подключается одной реализацией, без правок
маршрутов и пайплайна.

ComfyUI здесь не провайдер: это отдельный поток с промтом, очередью задач
и собственными файлами; он описан в `server/comfy.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np

from . import pipeline


class InpaintProvider(Protocol):
    name: str

    def available(self) -> bool: ...

    def inpaint(
        self, img: np.ndarray, mask: np.ndarray, *, lama_side: int
    ) -> tuple[np.ndarray, str, str | None]: ...


@dataclass
class OpenCVProvider:
    name: str = "opencv"

    def available(self) -> bool:
        return True

    def inpaint(
        self, img: np.ndarray, mask: np.ndarray, *, lama_side: int
    ) -> tuple[np.ndarray, str, str | None]:
        return pipeline.inpaint(img, mask, "opencv", lama_side=lama_side)


@dataclass
class LamaProvider:
    name: str = "lama"

    def available(self) -> bool:
        return bool(pipeline.lama_status()["ready"])

    def inpaint(
        self, img: np.ndarray, mask: np.ndarray, *, lama_side: int
    ) -> tuple[np.ndarray, str, str | None]:
        # pipeline.inpaint сам честно падает обратно на OpenCV с note,
        # если пакета нет или веса не загружены.
        return pipeline.inpaint(img, mask, "lama", lama_side=lama_side)


_REGISTRY: dict[str, InpaintProvider] = {
    "opencv": OpenCVProvider(),
    "lama": LamaProvider(),
}


def get(name: str) -> InpaintProvider:
    return _REGISTRY.get(name, _REGISTRY["opencv"])


def engines() -> list[dict[str, object]]:
    return [{"name": p.name, "available": p.available()} for p in _REGISTRY.values()]
