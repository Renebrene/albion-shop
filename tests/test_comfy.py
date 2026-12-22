from __future__ import annotations

import asyncio
import io
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from PIL import Image

from server import comfy as comfy_mod
from server.comfy import ComfyUI
from server.workflows import Workflow
from tests.conftest import make_image_bytes


class FakeComfy:
    """Мини-сервер ComfyUI для контрактных тестов адаптера (без GPU)."""

    def __init__(
        self,
        *,
        output_png: bytes | None = None,
        fail_prompt: bool = False,
        error_status: bool = False,
        never_finish: bool = False,
        prompt_delay: float = 0.0,
    ) -> None:
        self.output_png = output_png or make_image_bytes(16, 12, (0, 255, 0))
        self.fail_prompt = fail_prompt
        self.error_status = error_status
        self.never_finish = never_finish
        self.prompt_delay = prompt_delay
        self.uploads: list[dict[str, Any]] = []
        self.workflows: list[dict[str, Any]] = []
        self.client_ids: list[str] = []
        self.deleted: list[str] = []
        self.object_info_calls = 0
        self.stats_calls = 0
        self._lock = threading.Lock()
        self._n = 0
        self.active_prompts = 0
        self.max_active_prompts = 0
        self._prompts: dict[str, dict[str, Any]] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, data: Any) -> None:
                self._send(code, json.dumps(data).encode("utf-8"))

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(n) if n else b""

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path
                if path == "/system_stats":
                    fake.stats_calls += 1
                    self._json(200, {"system": {"os": "posix"}})
                    return
                if path == "/object_info/CheckpointLoaderSimple":
                    fake.object_info_calls += 1
                    self._json(
                        200,
                        {
                            "CheckpointLoaderSimple": {
                                "input": {
                                    "required": {
                                        "ckpt_name": [["model.safetensors", "second.ckpt"]]
                                    }
                                }
                            }
                        },
                    )
                    return
                if path.startswith("/history/"):
                    pid = path.rsplit("/", 1)[-1]
                    if fake.never_finish or pid not in fake._prompts:
                        self._json(200, {})
                        return
                    if fake.error_status:
                        self._json(
                            200,
                            {pid: {"status": {"status_str": "error"}, "outputs": {}}},
                        )
                        return
                    self._json(
                        200,
                        {
                            pid: {
                                "status": {"status_str": "success"},
                                "outputs": {
                                    "9": {
                                        "images": [
                                            {
                                                "filename": "out.png",
                                                "subfolder": "",
                                                "type": "output",
                                            }
                                        ]
                                    }
                                },
                            }
                        },
                    )
                    return
                if path == "/view":
                    qs = parse_qs(parsed.query)
                    if qs.get("filename") == ["out.png"] and qs.get("type") == ["output"]:
                        self._send(200, fake.output_png, "image/png")
                    else:
                        self._json(404, {"error": "not found"})
                    return
                self._json(404, {"error": "unknown path"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                raw = self._body()
                if path == "/upload/image":
                    m = re.search(rb'filename="([^"]+)"', raw)
                    name = m.group(1).decode("utf-8") if m else "unknown.png"
                    with fake._lock:
                        fake.uploads.append(
                            {
                                "name": name,
                                "overwrite_false": b'name="overwrite"' in raw
                                and b"\r\n\r\nfalse\r\n" in raw,
                                "body": raw,
                            }
                        )
                    self._json(200, {"name": name, "subfolder": "", "type": "input"})
                    return
                if path == "/prompt":
                    data = json.loads(raw.decode("utf-8"))
                    with fake._lock:
                        fake.workflows.append(data["prompt"])
                        fake.client_ids.append(data.get("client_id", ""))
                        fake.active_prompts += 1
                        fake.max_active_prompts = max(fake.max_active_prompts, fake.active_prompts)
                    if fake.prompt_delay:
                        time.sleep(fake.prompt_delay)
                    with fake._lock:
                        fake.active_prompts -= 1
                    if fake.fail_prompt:
                        self._json(400, {"error": "bad workflow"})
                        return
                    with fake._lock:
                        fake._n += 1
                        pid = f"p{fake._n}"
                        fake._prompts[pid] = {"ok": True}
                    self._json(200, {"prompt_id": pid, "number": fake._n})
                    return
                if path == "/history":
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    with fake._lock:
                        fake.deleted.extend(data.get("delete", []))
                    self._json(200, {})
                    return
                self._json(404, {"error": "unknown path"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> FakeComfy:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(comfy_mod, "POLL_INTERVAL", 0.005)


def test_comfy_alive_model_discovery_and_cache() -> None:
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, timeout=2.0)
        assert asyncio.run(c.alive(force=True)) is True
        assert asyncio.run(c.alive()) is True  # из кэша
        assert fake.stats_calls == 1
        assert asyncio.run(c.pick_model()) == "model.safetensors"
        assert asyncio.run(c.pick_model()) == "model.safetensors"
        assert fake.object_info_calls == 1

        configured = ComfyUI(url=fake.url, checkpoint="my.ckpt")
        assert asyncio.run(configured.pick_model()) == "my.ckpt"

    offline = ComfyUI(url="http://127.0.0.1:9", timeout=0.5)
    assert asyncio.run(offline.alive(force=True)) is False


def test_comfy_generate_unique_names_and_semaphore() -> None:
    base_png = make_image_bytes(24, 16, (10, 20, 30))
    mask_png = make_image_bytes(24, 16, (255, 255, 255))
    with FakeComfy(prompt_delay=0.08) as fake:
        c = ComfyUI(url=fake.url, timeout=5.0, concurrency=1, negative="neg")

        async def run_both() -> tuple[bytes, bytes]:
            t1 = asyncio.create_task(c.generate(base_png, mask_png, "remove trash", 12, 0.85, 111))
            t2 = asyncio.create_task(c.generate(base_png, mask_png, "remove trash", 12, 0.85, 222))
            return await asyncio.gather(t1, t2)

        r1, r2 = asyncio.run(run_both())
        assert r1 == fake.output_png and r2 == fake.output_png
        # Семафор concurrency=1: второй /prompt не начался до завершения первого.
        assert fake.max_active_prompts == 1
        assert len(fake.workflows) == 2

        names = [u["name"] for u in fake.uploads]
        assert len(names) == 4
        src_names = [n for n in names if n.startswith("shield_src_") and n.endswith(".png")]
        mask_names = [n for n in names if n.startswith("shield_mask_") and n.endswith(".png")]
        assert len(set(src_names)) == 2 and len(set(mask_names)) == 2
        assert all(u["overwrite_false"] for u in fake.uploads)
        assert len(set(fake.client_ids)) == 1

        prefixes = [wf["9"]["inputs"]["filename_prefix"] for wf in fake.workflows]
        assert len(set(prefixes)) == 2
        assert all(p.startswith("shield_studio_") for p in prefixes)
        for wf, src, mask in zip(fake.workflows, src_names, mask_names, strict=True):
            assert wf["1"]["inputs"]["ckpt_name"] == "model.safetensors"
            assert wf["2"]["inputs"]["image"] == src
            assert wf["3"]["class_type"] == "LoadImageMask"
            assert wf["3"]["inputs"]["image"] == mask
            assert wf["6"]["class_type"] == "VAEEncodeForInpaint"
            assert wf["4"]["inputs"]["text"] == "remove trash"
            assert wf["5"]["inputs"]["text"] == "neg"
            assert wf["7"]["inputs"]["steps"] == 12
            assert wf["7"]["inputs"]["denoise"] == 0.85
            assert wf["7"]["inputs"]["seed"] in (111, 222)


def test_comfy_generate_without_mask_and_configured_checkpoint() -> None:
    base_png = make_image_bytes(16, 16)
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, checkpoint="custom.ckpt", timeout=5.0)
        out = asyncio.run(c.generate(base_png, None, "make it clean", 8, 0.6, 7))
        assert out == fake.output_png
        assert len(fake.uploads) == 1
        wf = fake.workflows[0]
        assert wf["1"]["inputs"]["ckpt_name"] == "custom.ckpt"
        assert "3" not in wf
        assert wf["6"]["class_type"] == "VAEEncode"


def test_comfy_timeout_and_errors() -> None:
    base_png = make_image_bytes(8, 8)
    with FakeComfy(never_finish=True) as fake:
        c = ComfyUI(url=fake.url, timeout=0.05)
        with pytest.raises(TimeoutError, match="не завершил генерацию"):
            asyncio.run(c.generate(base_png, None, "p", 8, 0.8, 1, timeout=0.05))

    with FakeComfy(fail_prompt=True) as fake:
        c = ComfyUI(url=fake.url, timeout=2.0)
        with pytest.raises(RuntimeError, match="отклонил задачу"):
            asyncio.run(c.generate(base_png, None, "p", 8, 0.8, 1))

    with FakeComfy(error_status=True) as fake:
        c = ComfyUI(url=fake.url, timeout=2.0)
        with pytest.raises(RuntimeError, match="ошибке генерации"):
            asyncio.run(c.generate(base_png, None, "p", 8, 0.8, 1))
        # Выходы неудачной генерации тоже убираются из истории ComfyUI.
        assert fake.deleted == ["p1"]


def test_comfy_unreachable_server_raises() -> None:
    # Недоступный сервер → ошибка соединения (в API превращается в 502).
    c = ComfyUI(url="http://127.0.0.1:9", timeout=0.2)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(c.generate(make_image_bytes(8, 8), None, "p", 8, 0.8, 1, timeout=0.2))


def _png_size(raw_multipart: bytes) -> tuple[int, int]:
    """Размер PNG, вытащенного из multipart-тела загрузки."""
    start = raw_multipart.find(b"\x89PNG\r\n\x1a\n")
    end = raw_multipart.find(b"IEND", start) + 8
    return Image.open(io.BytesIO(raw_multipart[start:end])).size


def test_comfy_workflow_params_prescale_and_history_cleanup() -> None:
    base_png = make_image_bytes(24, 16)
    mask_png = make_image_bytes(24, 16, (255, 255, 255))
    wf = Workflow(
        name="tiny", resolution=8, grow_mask_by=3, sampler="euler", scheduler="simple", cfg=5.5
    )
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, timeout=5.0, workflow=wf)
        assert asyncio.run(c.generate(base_png, mask_png, "p", 10, 0.7, 5)) == fake.output_png
        posted = fake.workflows[0]
        assert posted["6"]["inputs"]["grow_mask_by"] == 3
        assert posted["7"]["inputs"]["sampler_name"] == "euler"
        assert posted["7"]["inputs"]["scheduler"] == "simple"
        assert posted["7"]["inputs"]["cfg"] == 5.5
        # Прескейл под модель: 24×16 → максимальная сторона 8 → 8×5.
        src = next(u for u in fake.uploads if u["name"].startswith("shield_src_"))
        mask = next(u for u in fake.uploads if u["name"].startswith("shield_mask_"))
        assert _png_size(src["body"]) == (8, 5)
        assert _png_size(mask["body"]) == (8, 5)
        # Выходы SaveImage удалены из истории после получения результата.
        assert fake.deleted == ["p1"]


def test_workflow_registry_and_fallback(tmp_path: Path) -> None:
    from server import workflows

    d = tmp_path / "wf"
    d.mkdir()
    (d / "a.json").write_text(
        json.dumps({"name": "a", "resolution": 1024, "grow_mask_by": 4, "cfg": 5}),
        encoding="utf-8",
    )
    (d / "bad.json").write_text("{not json", encoding="utf-8")
    reg = workflows.load_registry(d)
    assert reg["a"].resolution == 1024
    assert reg["a"].grow_mask_by == 4
    assert reg["a"].cfg == 5.0
    assert workflows.get("a", reg).name == "a"
    assert workflows.get("missing", reg).name == "default"
    assert {w["name"] for w in workflows.describe(reg)} == {"default", "a"}


def test_comfy_inpaint_model_graph_and_checkpoint_preference() -> None:
    base_png = make_image_bytes(16, 16)
    mask_png = make_image_bytes(16, 16, (255, 255, 255))
    wf = Workflow(name="inp", checkpoint="second.ckpt", inpaint_model=True, denoise_default=1.0)
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, timeout=5.0, workflow=wf)
        out = asyncio.run(c.generate(base_png, mask_png, "clean sky", 8, 1.0, 3))
        assert out == fake.output_png
        posted = fake.workflows[0]
        assert posted["1"]["inputs"]["ckpt_name"] == "second.ckpt"
        cond = posted["6"]
        assert cond["class_type"] == "InpaintModelConditioning"
        assert cond["inputs"]["pixels"] == ["2", 0]
        assert cond["inputs"]["mask"] == ["3", 0]
        assert cond["inputs"]["vae"] == ["1", 2]
        assert cond["inputs"]["noise_mask"] is True
        assert posted["7"]["inputs"]["positive"] == ["6", 0]
        assert posted["7"]["inputs"]["negative"] == ["6", 1]
        assert posted["7"]["inputs"]["latent_image"] == ["6", 2]
        assert "grow_mask_by" not in cond["inputs"]

    # Рекомендованных весов нет в ComfyUI — берём первый доступный checkpoint.
    wf_missing = Workflow(name="inp", checkpoint="absent.ckpt", inpaint_model=True)
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, timeout=5.0, workflow=wf_missing)
        asyncio.run(c.generate(base_png, mask_png, "p", 4, 1.0, 1))
        assert fake.workflows[0]["1"]["inputs"]["ckpt_name"] == "model.safetensors"


def test_workflow_registry_parses_checkpoint_and_inpaint_model(tmp_path: Path) -> None:
    from server import workflows

    d = tmp_path / "wf"
    d.mkdir()
    (d / "sdxl-inpaint.json").write_text(
        json.dumps(
            {
                "name": "sdxl-inpaint",
                "checkpoint": "sd_xl_base_1.0_inpainting_0.1.safetensors",
                "inpaint_model": True,
                "resolution": 1024,
                "denoise_default": 1.0,
            }
        ),
        encoding="utf-8",
    )
    reg = workflows.load_registry(d)
    wf = reg["sdxl-inpaint"]
    assert wf.checkpoint == "sd_xl_base_1.0_inpainting_0.1.safetensors"
    assert wf.inpaint_model is True
    assert wf.denoise_default == 1.0
    described = {w["name"]: w for w in workflows.describe(reg)}
    assert described["sdxl-inpaint"]["inpaint_model"] is True
    assert described["default"]["checkpoint"] == ""


def test_comfy_inpaint_model_grows_mask_before_upload() -> None:
    base_png = make_image_bytes(32, 32)
    # Маленький белый квадрат в чёрной маске: после расширения белых пикселей больше.
    mask = Image.new("L", (32, 32), 0)
    for y in range(14, 18):
        for x in range(14, 18):
            mask.putpixel((x, y), 255)
    buf = io.BytesIO()
    mask.save(buf, "PNG")
    wf = Workflow(name="inp", inpaint_model=True, grow_mask_by=3)
    with FakeComfy() as fake:
        c = ComfyUI(url=fake.url, timeout=5.0, workflow=wf)
        asyncio.run(c.generate(base_png, buf.getvalue(), "p", 4, 1.0, 1))
        uploaded = next(u for u in fake.uploads if u["name"].startswith("shield_mask_"))
        start = uploaded["body"].find(b"\x89PNG\r\n\x1a\n")
        end = uploaded["body"].find(b"IEND", start) + 8
        grown = Image.open(io.BytesIO(uploaded["body"][start:end])).convert("L")
        white = sum(1 for v in grown.getdata() if v > 127)
        assert white > 16
        assert grown.size == (32, 32)
        # В графе маска всё ещё подаётся в InpaintModelConditioning.
        posted = fake.workflows[0]
        assert posted["6"]["class_type"] == "InpaintModelConditioning"
