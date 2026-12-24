#!/bin/bash

# Внутренний порт контейнера; на тестовом сервере публикуется 10658
# (docker-compose.yml: "${APP_PORT:-10658}:${PORT:-8080}").
exec python3.13 -m streamlit run app.py \
  --server.address "0.0.0.0" \
  --server.port "${PORT:-8080}" \
  --server.headless true \
  --server.maxUploadSize "${MAX_UPLOAD_MB:-50}" \
  --server.fileWatcherType none \
  --browser.gatherUsageStats false
