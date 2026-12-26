#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Verify a built image without a registry, model credentials or host mounts.
set -euo pipefail
image=${1:?Usage: bash smoke.sh IMAGE}
cd "$(dirname "$0")"

cleanup() {
    if [[ -n ${cid:-} ]]; then docker rm -f "$cid" >/dev/null; fi
    if [[ -n ${data:-} ]]; then docker volume rm "$data" >/dev/null; fi
}
trap cleanup EXIT
data=$(docker volume create)

JIUWEN_MEMORY_API_KEY=$(openssl rand -hex 32)
export JIUWEN_MEMORY_API_KEY
for phase in write reopen; do
    cid=$(docker run -d --network none -v "$data:/app/agent-memory/data" \
        -e JIUWEN_MEMORY_EE_INTERNAL=true -e JIUWEN_MEMORY_API_KEY "$image")
    docker exec -i "$cid" /usr/local/bin/python3 - "$phase" <<'PY'
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml

host = "http://127.0.0.1:8137"
assert (os.geteuid(), os.getegid()) == (1000, 1000)
assert os.getcwd() == "/app/agent-memory"
for _ in range(60):
    try:
        with urlopen(host + "/healthz", timeout=2) as response:
            assert response.status == 200
            break
    except OSError:
        time.sleep(1)
else:
    raise RuntimeError("Agent Memory did not become healthy")

with open("/app/agent-memory/config/config.yml") as stream:
    memory = yaml.safe_load(stream)["memory_api"]
assert memory["llm"]["default"] == "echo"
assert memory["extractor"]["default"]["target"] == "keyword"
assert memory["embedder"]["default"] == "hashing" and memory["globals"]["embedder_dim"] == 64
security = memory["security"]["default"]
assert security["params"]["authenticator"]["target"] == "trusted"
assert os.environ["JIUWEN_MEMORY_API_KEY"] not in str(memory)
assert not Path("/run/memory-keys").exists()


def post(method, payload, user="sample", space="main", key=os.environ["JIUWEN_MEMORY_API_KEY"]):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    if user:
        headers.update({
            "X-Org-Id": "test", "X-Space-Id": space, "X-Principal-Type": "user",
            "X-Principal-Id": user,
        })
    request = Request(host + "/v1/" + method, json.dumps(payload).encode(), headers)
    with urlopen(request, timeout=15) as response:
        assert response.status == 200
        return response.read().decode()


scope = dict(org="test", user="sample", agent="main_agent", session="one", space="main")
context = dict(scope=scope, extensions={"coords": {"project": "default"}})
document = dict(md_filename="MEMORY.md", context=context)
valid = os.environ["JIUWEN_MEMORY_API_KEY"]
for user, space, key, status in (
    ("sample", "main", "", 401), ("sample", "main", "wrong", 401), ("", "main", valid, 401),
    ("other", "main", valid, 403), ("sample", "other", valid, 403),
):
    try:
        post("read_md_file", document, user, space, key)
    except HTTPError as exc:
        assert exc.code == status, (exc.code, status)
    else:
        raise AssertionError("Missing or mismatched identity was accepted")

if sys.argv[1] == "write":
    result = post("batch_add", dict(scope=scope, items=[{"content": "My preferred compiler is EE42."}],
                                    system_metadata={"project": "default"}))
    assert not json.loads(result)["outcomes"][0]["error"]
assert "EE42" in post("read_md_file", document)
scope["session"] = "two"
assert "EE42" in post("search", dict(context=context, query="preferred compiler", top_k=3))
print(sys.argv[1], "passed: health, trusted user and Bot isolation, document and cross-session recall")
PY
    docker stop "$cid" >/dev/null
    docker rm "$cid" >/dev/null
    cid=
done

# Check the optional backends and startup hook without network access.
docker run --rm -i --network none "$image" /usr/local/bin/python3 - <<'PY'
import runpy
from pathlib import Path

import pymysql

from jiuwen_memory.common.llm.llm_impl._anthropic_messages import Messages

assert callable(Messages.invoke)
assert not pymysql.connect(defer_connect=True).open

source = Path("/tmp/agent-memory-config.yml")
destination = Path("config/config.yml")
hook = "docker/jiuwenswarm-ee/update_conf.py"
override = b"memory_api:\n  globals:\n    chunk_size: 128\n# Keep this comment.\n"
source.write_bytes(override)
runpy.run_path(hook, run_name="__main__")
assert destination.read_bytes() == override
assert destination.stat().st_mode & 0o777 == 0o600
source.write_bytes(b"")
runpy.run_path(hook, run_name="__main__")
assert b"embedder_dim: 64" in destination.read_bytes()
PY
