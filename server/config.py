"""Настройки приложения (переменные окружения / .env).

Поля называются так же, как переменные окружения, чтобы pydantic-settings
читал их напрямую (STUDIO_TEMP, STUDIO_PREVIEW, COMFYUI_URL, ...).
Все экземпляры приложения получают собственный Settings через create_app(),
поэтому тесты и несколько процессов/воркеров не делят глобальные константы.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_NEGATIVE = "blurry, low quality, artifacts, watermark, text, distorted"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- хранилище и лимиты ---
    STUDIO_TEMP: Path = ROOT / "temp"
    # SQLite с метаданными сессий и задач (по умолчанию внутри каталога сессий).
    STUDIO_DB: Path | None = None
    # Время жизни черновиков и закреплённых сессий, дни (0 — не удалять по TTL).
    STUDIO_TTL_DRAFTS_DAYS: float = Field(7.0, ge=0, le=3650)
    STUDIO_TTL_PINNED_DAYS: float = Field(30.0, ge=0, le=3650)
    # Общая квота каталога сессий, ГБ (0 — без квоты).
    STUDIO_MAX_GB: float = Field(10.0, ge=0, le=100_000)
    STUDIO_MAX_UPLOAD_MB: int = Field(40, ge=1, le=512)
    STUDIO_MAX_PIXELS: int = Field(60_000_000, ge=1_000_000, le=400_000_000)
    STUDIO_MAX_SIDE: int = Field(4096, ge=512, le=8192)
    STUDIO_PREVIEW: int = Field(1400, ge=256, le=4096)
    STUDIO_HISTORY_LIMIT: int = Field(10, ge=1, le=50)
    STUDIO_LAMA_SIDE: int = Field(2048, ge=512, le=4096)
    STUDIO_MAX_JSON_MB: int = Field(16, ge=1, le=256)

    # --- конкурентность / многоклиентность ---
    # Сколько тяжёлых композитов (preview/export) считается одновременно.
    STUDIO_COMPOSE_CONCURRENCY: int = Field(2, ge=1, le=32)
    # Сколько операций удаления объектов считается одновременно (LaMa внутри
    # дополнительно сериализуется собственной блокировкой GPU).
    STUDIO_INPAINT_CONCURRENCY: int = Field(2, ge=1, le=32)
    # Сколько задач одновременно отправляется в ComfyUI (GPU-нагрузка).
    STUDIO_COMFY_CONCURRENCY: int = Field(1, ge=1, le=8)
    # Единый GPU-слот для всех тяжёлых задач (LaMa и ComfyUI): по умолчанию 1,
    # остальные задачи ждут в очереди с сообщением клиенту.
    STUDIO_GPU_CONCURRENCY: int = Field(1, ge=1, le=8)
    # Владелец сессий в локальном режиме (без аутентификации). При появлении
    # пользователей в этапе 2 заменяется реальным owner_id.
    STUDIO_DEFAULT_OWNER: str = "local"

    # --- ComfyUI ---
    COMFYUI_URL: str = "http://127.0.0.1:8188"
    COMFYUI_CHECKPOINT: str = ""
    # Активный шаблон воркфлоу и каталог реестра (server/workflows/*.json).
    COMFYUI_WORKFLOW: str = "default"
    COMFYUI_WORKFLOWS_DIR: Path = ROOT / "server" / "workflows"
    COMFYUI_NEGATIVE: str = DEFAULT_NEGATIVE
    COMFYUI_TIMEOUT: float = Field(240.0, ge=5.0, le=3600.0)

    # --- автопоиск щита (план 4.3) ---
    # ONNX-модель YOLO-World (в git не хранится; см. scripts/export_detector.py).
    STUDIO_SHIELD_MODEL: Path = ROOT / "models" / "billboard-yolov8s-worldv2.onnx"
    # auto — ML при наличии модели, иначе классический контурный детектор.
    STUDIO_SHIELD_ENGINE: Literal["auto", "ml", "classic"] = "auto"
    STUDIO_SHIELD_CONF: float = Field(0.4, ge=0.05, le=0.95)
    # Одновременных запросов автопоиска (инференс сериализуется внутри detect).
    STUDIO_SHIELD_CONCURRENCY: int = Field(2, ge=1, le=8)

    # --- прочее ---
    # Каталог резервных копий и сколько последних архивов хранить (этап 5.3).
    STUDIO_BACKUP_DIR: Path = ROOT / "backups"
    STUDIO_BACKUP_KEEP: int = Field(14, ge=1, le=365)
    STUDIO_ENABLE_DOCS: bool = False
    STUDIO_LOG_LEVEL: str = "INFO"

    @property
    def max_upload_bytes(self) -> int:
        return int(self.STUDIO_MAX_UPLOAD_MB) * 1024 * 1024

    @property
    def max_json_bytes(self) -> int:
        return int(self.STUDIO_MAX_JSON_MB) * 1024 * 1024

    @property
    def db_path(self) -> Path:
        return Path(self.STUDIO_DB) if self.STUDIO_DB else Path(self.STUDIO_TEMP) / "studio.db"

    @property
    def max_storage_bytes(self) -> int:
        return int(float(self.STUDIO_MAX_GB) * 1024**3)
