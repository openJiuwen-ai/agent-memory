"""Check the current Compose project using throwaway test data and an issued key."""

import json
import logging
import os
import shutil
import subprocess
import urllib.error
import urllib.request


def compose(*args):
    docker = shutil.which("docker")
    if docker is None:
        raise FileNotFoundError("docker is required for the Compose smoke test")
    return subprocess.check_output([os.path.abspath(docker), "compose", *args], text=True).strip()


def request(path, expected, key=None, body=None):
    address = compose("port", "agent-memory", "8137")
    port = int(address.rsplit(":", 1)[1])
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


def main():
    root = os.environ["AGENT_MEMORY_ROOT_API_KEY"]
    scope = {"org": "ci", "user": "smoke"}
    request("readyz", 200)
    if "/v1/list" not in request("openapi.json", 200)["paths"]:
        raise RuntimeError("list is missing from OpenAPI")
    request("v1/list", 401, "invalid", {"scope": scope})
    issued = request("v1/admin/keys", 200, root, {"actor": scope, "role": "user"})
    request("v1/list", 200, issued["key"], {"scope": scope})
    compose(
        "up", "-d", "--force-recreate", "--no-deps", "--no-build",
        "--pull", "never", "--wait", "--wait-timeout", "120", "agent-memory",
    )
    request("v1/list", 200, issued["key"], {"scope": scope})
    request("v1/admin/keys/revoke", 200, root, {"key_fp": issued["key_fp"]})
    request("v1/list", 401, issued["key"], {"scope": scope})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
