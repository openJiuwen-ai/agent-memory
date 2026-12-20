"""Verify a Compose delivery using a unique test subject and the container's maintenance tool."""

import argparse
import getpass
import json
import logging
import os
import shutil
import subprocess
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def compose(*args, stdin=None):
    docker = shutil.which("docker")
    if docker is None:
        raise FileNotFoundError("docker is required for the Compose smoke test")
    return subprocess.check_output(
        [os.path.abspath(docker), "compose", *args], text=True, input=stdin,
    ).strip()


def request(port, path, expected, key=None, body=None):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            status = response.status
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        payload = {}
    if status != expected:
        raise RuntimeError(f"{path}: expected {expected}, received {status}")
    logging.info("%s %s", path, status)
    return payload


def maintenance(root, *args):
    return json.loads(compose(
        "exec", "-T", "agent-memory", "python", "-m", "jiuwen_memory.api._credential_maintenance",
        "--config", "/config/config.yml", *args, stdin=root + "\n",
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="also verify real write and search")
    args = parser.parse_args()
    root = os.environ.get("AGENT_MEMORY_ROOT_API_KEY") or getpass.getpass("ROOT API Key: ")
    scope = {"org": "delivery-smoke", "user": uuid.uuid4().hex}
    subject = ("--org", scope["org"], "--user", scope["user"])
    bundle_doc = Path("openapi.json")
    if bundle_doc.is_file():
        doc = json.loads(bundle_doc.read_text())
        generated = compose(
            "exec", "-T", "agent-memory", "python", "-m",
            "jiuwen_memory_entry.core.openapi_contract",
            "--config", "/config/config.yml", "--profile", doc["x-delivery-profile"],
        )
        if doc != json.loads(generated) or "/v1/list" not in doc["paths"]:
            raise RuntimeError("bundled OpenAPI does not match the installed profile")

    raw = compose("ps", "--format", "json")
    services = (
        json.loads(raw) if raw.startswith("[") else [json.loads(line) for line in raw.splitlines()]
    )
    expected = {"agent-memory", "elasticsearch"} | (
        {"postgres"} if any(s["Service"] == "postgres" for s in services)
        else {"redis", "etcd", "minio", "milvus"}
    )
    healthy = {s["Service"] for s in services if s["Health"] == "healthy"}
    missing = expected - healthy
    if missing:
        raise RuntimeError(f"unhealthy dependencies or service: {sorted(missing)}")
    port = int(compose("port", "agent-memory", "8137").rsplit(":", 1)[1])
    request(port, "healthz", 200)
    request(port, "v1/list", 401, "invalid", {"scope": scope})
    issued = maintenance(root, "issue", *subject, "--role", "user")
    key, key_fp = issued["key"], issued["key_fp"]
    try:
        request(port, "v1/list", 200, key, {"scope": scope})
        if args.write:
            marker = f"penguin delivery memory {scope['user']}"
            request(port, "v1/add", 200, key, {"scope": scope, "content": marker})
            search = request(
                port, "v1/search", 200, key, {"context": {"scope": scope}, "query": marker},
            )
            if marker not in json.dumps(search):
                raise RuntimeError("the written memory was not found")
        compose(
            "up", "-d", "--force-recreate", "--no-deps", "--no-build",
            "--pull", "never", "--wait", "--wait-timeout", "120", "agent-memory",
        )
        request(port, "v1/list", 200, key, {"scope": scope})
        if args.write:
            search = request(
                port, "v1/search", 200, key, {"context": {"scope": scope}, "query": marker},
            )
            if marker not in json.dumps(search):
                raise RuntimeError("the written memory was not recovered after recreation")
        candidates = maintenance(root, "list", *subject)["keys"]
        if len(candidates) != 1 or candidates[0]["key_fp"] != key_fp:
            raise RuntimeError("expected exactly one credential for the unique smoke subject")
    finally:
        try:
            revoked = maintenance(root, "revoke", key_fp)["revoked"]
        except (OSError, subprocess.CalledProcessError, ValueError, KeyError, RuntimeError) as exc:
            raise RuntimeError(f"verify and revoke smoke credential key_fp={key_fp}") from exc
        if not revoked:
            raise RuntimeError(f"smoke credential not revoked: key_fp={key_fp}")
    request(port, "v1/list", 401, key, {"scope": scope})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
