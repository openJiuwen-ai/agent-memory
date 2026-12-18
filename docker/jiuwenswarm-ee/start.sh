#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
set -euo pipefail
umask 0002

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Use the system interpreter even when the UBI virtual environment is on PATH.
/usr/local/bin/python3 "$SCRIPT_DIR/update_conf.py"

config=/app/agent-memory/config/config.yml
if [[ ! -f "$config" || ! -r "$config" ]]; then
    echo "[start.sh] Cannot read $config" >&2
    exit 1
fi
if [[ ! -d /app/agent-memory/data || ! -w /app/agent-memory/data ]]; then
    echo "[start.sh] Data directory /app/agent-memory/data is not writable" >&2
    exit 1
fi

if [[ "${JIUWEN_MEMORY_ISSUE_TENANT_KEYS:-false}" == true ]]; then
    exec /usr/local/bin/python3 "$SCRIPT_DIR/serve.py" "$config"
fi
exec /usr/local/bin/python3 -m jiuwen_memory_entry.http_server \
    --auth-mode required --host 0.0.0.0 --port 8137 "$config"
