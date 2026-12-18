# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Startup entry used by the three delivered Compose templates."""

import logging
import os
import sys


def main() -> int:
    if not os.environ.get("AGENT_MEMORY_ROOT_API_KEY", "").strip():
        logging.getLogger(__name__).error("Set a non-blank AGENT_MEMORY_ROOT_API_KEY in .env")
        return 2

    from jiuwen_memory_entry.http_server.__main__ import main as serve

    return serve()


if __name__ == "__main__":
    sys.exit(main())
