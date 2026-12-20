# syntax=docker/dockerfile:1
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# agent-memory application image for remote embedding/rerank services.
#
# This image intentionally does not install torch / FlagEmbedding / transformers
# or the project [embed] extra. Embedding and rerank are provided by external HTTP
# services configured in config.yml.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY jiuwen_memory ./jiuwen_memory
COPY jiuwen_memory_entry ./jiuwen_memory_entry

# [deploy] provides Milvus / Elasticsearch / Redis / YAML clients (incl. httpx
# for the outbound api_reranker calls); [security] provides argon2-cffi for the
# api_key authenticator + sqlite key store.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip \
    && pip install -e ".[deploy,security]"

COPY scripts ./scripts

RUN install -d -m 0700 /var/lib/agent-memory

EXPOSE 8137

CMD ["python", "-m", "jiuwen_memory_entry.http_server._compose", \
     "--host", "0.0.0.0", "--port", "8137", "/config/config.yml"]
