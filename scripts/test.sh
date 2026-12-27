#!/usr/bin/env bash
set -euo pipefail
# Run the slow coverage tests too (B66 item 2): they are the gate on the
# block-bootstrap ranges and are skipped unless this is set.
export SP_RUN_SLOW="${SP_RUN_SLOW:-1}"
exec uv run pytest "$@"
