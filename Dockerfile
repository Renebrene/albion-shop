FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server/requirements.txt server/requirements.txt
RUN pip install -r server/requirements.txt

# INSTALL_LAMA=1 — GPU-профиль: torch (CUDA) + LaMa
ARG INSTALL_LAMA=0
RUN if [ "$INSTALL_LAMA" = "1" ]; then \
      pip install torch torchvision && pip install simple-lama-inpainting; \
    fi

COPY server server
COPY web web
RUN mkdir -p /app/temp

EXPOSE 8000
CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8000"]
