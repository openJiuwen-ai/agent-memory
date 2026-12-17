#!/usr/bin/env bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Verify a built image without a registry, model credentials or host mounts.
set -euo pipefail
image=${1:?Usage: bash smoke.sh IMAGE}
cd "$(dirname "$0")"

cleanup() {
    if [[ -n ${cid:-} ]]; then docker rm -f "$cid" >/dev/null; fi
    if [[ -n ${keys:-} ]]; then docker volume rm "$keys" >/dev/null; fi
    if [[ -n ${data:-} ]]; then docker volume rm "$data" >/dev/null; fi
}
trap cleanup EXIT
data=$(docker volume create)
keys=$(docker volume create)

for phase in write reopen; do
    cid=$(docker run -d --network none -v "$data:/app/agent-memory/data" -v "$keys:/run/memory-keys" \
        -e JIUWEN_MEMORY_ISSUE_TENANT_KEYS=true "$image")
    docker exec -i "$cid" /usr/local/bin/python3 - "$phase" <<'PY'
import hashlib
import json
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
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
root = security["params"]["authenticator"]["params"]["root_api_key"]
directory = Path("/run/memory-keys/tenants")
tenant = hashlib.md5(b"test::main::sample", usedforsecurity=False).hexdigest()
path = directory / tenant


def ensure_key(user):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect("/run/memory-keys/issuer/issue.sock")
        client.sendall(json.dumps(["test", "main", user]).encode() + b"\n")
        assert client.recv(32) == b"ok\n"
    return path.read_text()


if sys.argv[1] == "write":
    assert not path.exists()
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert len(set(pool.map(ensure_key, ["sample"] * 3))) == 1
    ensure_key("other")
key = path.read_text()
assert key and key != root and path.stat().st_mode & 0o777 == 0o600
signature = f"{path.stat().st_mtime_ns} {hashlib.sha256(key.encode()).hexdigest()}"
marker = Path("data/first-install")
if sys.argv[1] == "write":
    marker.write_text(signature)
else:
    assert marker.read_text() == signature


def post(method, payload, token=key):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(host + "/v1/" + method, json.dumps(payload).encode(), headers)
    with urlopen(request, timeout=15) as response:
        assert response.status == 200
        return response.read().decode()


scope = dict(org="test", user=tenant, agent="main", session="one", space="")
context = dict(scope=scope, extensions={"coords": {"project": "default"}})
document = dict(md_filename="MEMORY.md", context=context)
other = hashlib.md5(b"test::main::other", usedforsecurity=False).hexdigest()
for token, status in (("", 401), ("invalid", 401), ((directory / other).read_text(), 403)):
    try:
        post("read_md_file", document, token)
    except HTTPError as exc:
        assert exc.code == status, (exc.code, status)
    else:
        raise AssertionError("Unauthenticated or cross-tenant read was accepted")

if sys.argv[1] == "write":
    result = post("batch_add", dict(scope=scope, items=[{"content": "My preferred compiler is EE42."}],
                                    system_metadata={"project": "default"}))
    assert not json.loads(result)["outcomes"][0]["error"]
assert "EE42" in post("read_md_file", document)
scope["session"] = "two"
assert "EE42" in post("search", dict(context=context, query="preferred compiler", top_k=3))
print(sys.argv[1], "passed: health, tenant key reuse, isolation, document and cross-session recall")
PY
    docker stop "$cid" >/dev/null
    docker rm "$cid" >/dev/null
    cid=
done

# Exercise the same startup hook with a node file and an empty FileOrCreate placeholder.
docker run --rm -i --network none "$image" /usr/local/bin/python3 - <<'PY'
import runpy
from pathlib import Path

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
