FROM node:22-bookworm-slim AS node-deps
WORKDIR /deps
COPY package.json package-lock.json ./
RUN npm ci --omit=dev

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/patchright

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg nodejs xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m patchright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY app/ ./app/
COPY skills/ ./skills/
COPY config.example.yaml ./config.example.yaml
COPY --from=node-deps /deps/node_modules ./node_modules/

EXPOSE 18766
CMD ["xvfb-run", "-a", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "18766"]
