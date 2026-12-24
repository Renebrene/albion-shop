from __future__ import annotations

import base64
import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server.config import Settings
from server.main import create_app


def make_image_bytes(
    width: int = 160,
    height: int = 120,
    color: tuple[int, int, int] = (40, 120, 200),
    fmt: str = "PNG",
    *,
    mode: str = "RGB",
    noise: bool = False,
    exif_orientation: int | None = None,
    **save_kwargs: Any,
) -> bytes:
    """Синтетическое изображение в памяти (без файлов на диске)."""
    if noise:
        rng = np.random.default_rng(42)
        arr = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
        img = Image.fromarray(arr, "RGB")
    else:
        base_color = color if mode == "RGB" else (*color[:3], 255)
        img = Image.new(mode, (width, height), base_color)
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        save_kwargs["exif"] = exif
    buf = io.BytesIO()
    img.save(buf, fmt, **save_kwargs)
    return buf.getvalue()


def make_mask_data_url(
    width: int,
    height: int,
    rects: list[tuple[int, int, int, int]] | None = None,
) -> str:
    """PNG-маска с белыми прямоугольниками (x0, y0, x1, y1) на чёрном фоне."""
    arr = np.zeros((height, width), dtype=np.uint8)
    if rects is None:
        rects = [(10, 10, 40, 40)]
    for x0, y0, x1, y1 in rects:
        arr[y0:y1, x0:x1] = 255
    buf = io.BytesIO()
    Image.fromarray(arr, "L").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def decode_image(data: bytes) -> np.ndarray:
    """Байты изображения → BGR-массив (как на сервере)."""
    import cv2

    arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert arr is not None, "Ответ не является изображением"
    return arr


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "STUDIO_TEMP": tmp_path / "temp",
        "STUDIO_DB": tmp_path / "studio.db",
        "STUDIO_ENABLE_DOCS": False,
        "STUDIO_MAX_UPLOAD_MB": 2,
        "STUDIO_MAX_PIXELS": 4_000_000,
        "STUDIO_MAX_SIDE": 4096,
        "STUDIO_PREVIEW": 400,
        "STUDIO_HISTORY_LIMIT": 5,
        "STUDIO_LAMA_SIDE": 512,
        "STUDIO_MAX_JSON_MB": 8,
        "STUDIO_COMPOSE_CONCURRENCY": 2,
        "STUDIO_INPAINT_CONCURRENCY": 2,
        "STUDIO_COMFY_CONCURRENCY": 1,
        "STUDIO_DEFAULT_OWNER": "local",
        "COMFYUI_URL": "http://127.0.0.1:9",
        "COMFYUI_TIMEOUT": 5.0,
        # Тесты по умолчанию идут без ONNX-модели: контурный fallback.
        "STUDIO_SHIELD_MODEL": tmp_path / "no-shield-model.onnx",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def app_client(settings: Settings) -> Iterator[tuple[TestClient, Any]]:
    """Клиент + доступ к app.state.services (для подмены ComfyUI и т.п.)."""
    app = create_app(settings)
    with TestClient(app) as c:
        yield c, app.state.services
