# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Serve the Portal page and its packaged artwork from either HTTP host."""

import re
from http.server import BaseHTTPRequestHandler
from importlib.resources import files


def serve_portal_file(
    handler: BaseHTTPRequestHandler, path: str, *, privacy_available: bool = False,
) -> bool:
    package = files("jiuwen_memory_entry.portal")
    if path.rstrip("/") == "/portal":
        resource = package.joinpath("index.html")
        content_type = "text/html; charset=utf-8"
    elif path in {
        "/portal/video.js", "/portal/video.css", "/portal/video-preview.js",
        "/portal/task_memory.js", "/portal/task_memory.css",
    }:
        name = path.rsplit("/", 1)[1]
        resource = package.joinpath(name)
        content_type = "text/css" if name.endswith(".css") else "text/javascript"
    else:
        match = re.fullmatch(
            r"/portal/assets/(agent-[a-z0-9_-]{1,128}\.png|overview-emblem\.png|memory-empty\.svg)",
            path.partition("?")[0],
        )
        if not match:
            return False
        resource = package.joinpath("assets", match[1])
        content_type = "image/svg+xml" if match[1].endswith(".svg") else "image/png"

    try:
        data = resource.read_bytes()
    except FileNotFoundError:
        return False
    if privacy_available and path.rstrip("/") == "/portal":
        data = data.replace(b'data-privacy="off"', b'data-privacy="on"', 1)
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(data)),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    handler.send_response(200)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(data)
    return True
