# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

USER root
ARG PIP_EXTRA_ARGS="-i https://mirrors.aliyun.com/pypi/simple/"

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash app \
    && mkdir -p /app/agent-memory/config /app/agent-memory/data \
    && chown -R 1000:0 /app/agent-memory /home/app \
    && chmod -R g+rwX /app/agent-memory /home/app

WORKDIR /app/agent-memory
COPY pyproject.toml LICENSE Open_Source_Software_Notice.txt ./
COPY jiuwen_memory/ jiuwen_memory/
COPY jiuwen_memory_entry/ jiuwen_memory_entry/
COPY jiuwen_memory_adapter/ jiuwen_memory_adapter/
RUN UV_HTTP_TIMEOUT=300 uv pip install --system --no-cache \
    -e '.[local,security,anthropic]' 'anthropic==0.125.0' 'PyMySQL[rsa]==1.2.4' \
    ${PIP_EXTRA_ARGS}

COPY docker/jiuwenswarm-ee/start.sh docker/jiuwenswarm-ee/update_conf.py \
     docker/jiuwenswarm-ee/config.example.yml docker/jiuwenswarm-ee/serve.py docker/jiuwenswarm-ee/
RUN chmod 0755 docker/jiuwenswarm-ee/start.sh

ENV HOME=/home/app \
    PATH=/usr/local/bin:$PATH:/home/app/.local/bin \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 1000:1000
# Check optional backends with the interpreter and user that start the service.
RUN /usr/local/bin/python3 -B -c "from anthropic import AsyncAnthropic; from pymysql import connect"
EXPOSE 8137 8138
STOPSIGNAL SIGTERM
CMD ["/app/agent-memory/docker/jiuwenswarm-ee/start.sh"]
