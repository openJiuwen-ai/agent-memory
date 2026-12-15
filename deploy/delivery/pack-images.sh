#!/usr/bin/env bash
# The packer uses Python 3.11+ and the repository's PyYAML dependency.
set -euo pipefail
exec python3 "$(dirname "$0")/pack_images.py" "$@"
