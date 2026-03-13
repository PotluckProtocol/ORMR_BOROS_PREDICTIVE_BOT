FROM node:20-slim AS sdk-builder

WORKDIR /app/sdk
COPY sdk/package.json sdk/package-lock.json* ./
RUN npm ci --omit=dev 2>/dev/null || npm install --omit=dev
COPY sdk/tsconfig.json ./
COPY sdk/src/ ./src/
RUN npx tsc

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=sdk-builder /app/sdk/dist/ ./sdk/dist/
COPY --from=sdk-builder /app/sdk/node_modules/ ./sdk/node_modules/
COPY sdk/package.json ./sdk/

COPY src/ ./src/
COPY run_bot.py watchdog.py start.sh ./
RUN chmod +x start.sh

RUN mkdir -p data/cache data/boros_logs

ENV PYTHONUNBUFFERED=1
ENV PYTHONIOENCODING=utf-8
ENV NODE_ENV=production

EXPOSE 3001

CMD ["./start.sh"]
