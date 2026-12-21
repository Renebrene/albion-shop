# syntax=docker/dockerfile:1
# «Щит·Студия»: CPU-профиль по умолчанию, GPU-профиль — сборка с INSTALL_LAMA=1.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/app \
    STUDIO_TEMP=/app/temp

# libglib2.0-0 нужен части сборок OpenCV; остальное ставится из wheels.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server/requirements.txt server/requirements.txt
COPY server/requirements-gpu.txt server/requirements-gpu.txt
RUN pip install --no-cache-dir -r server/requirements.txt

# INSTALL_LAMA=1 — GPU-профиль: torch (CUDA) + LaMa. Требует NVIDIA GPU на хосте.
ARG INSTALL_LAMA=0
RUN if [ "$INSTALL_LAMA" = "1" ]; then \
      pip install --no-cache-dir -r server/requirements-gpu.txt; \
    fi

COPY server server
COPY web web

# Непривилегированный пользователь; каталоги данных принадлежат ему, чтобы
# named volume в docker compose наследовал владельца.
RUN mkdir -p /app/temp /app/.cache \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin app \
    && chown -R app:app /app

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

# Один процесс: сессии и их блокировки живут в памяти (SQLite/мультиворкер — этап 2).
CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8000"]
