# syntax=docker/dockerfile:1
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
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

# [security] provides argon2-cffi for the api_key authenticator.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip \
    && pip install -e ".[deploy,security]"

COPY scripts ./scripts

RUN groupadd --gid 10001 agentmemory \
    && useradd --uid 10001 --gid agentmemory --create-home \
        --home-dir /home/agentmemory --shell /usr/sbin/nologin agentmemory

RUN install -d -m 0700 -o 10001 -g 10001 /var/lib/agent-memory

USER 10001:10001

EXPOSE 8137

CMD ["python", "-m", "jiuwen_memory_entry.http_server._compose", \
     "--host", "0.0.0.0", "--port", "8137", "/config/config.yml"]
