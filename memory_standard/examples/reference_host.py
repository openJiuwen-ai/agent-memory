"""Start the local Reference Host using the same CLI as `mp reference serve`."""

from __future__ import annotations

import sys

from memory_protocol.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["reference", "serve", *sys.argv[1:]]))
