#!/usr/bin/env bash
set -e

# Runs this checkout's LFS client. Setup, updates, and branch switches run the
# copy in the checkout they switch to.
cd "$(dirname "$0")/.."

if [ "${1:-}" = "pull" ]; then
  ./lfs.py "$@"
  # the big model's ONNX for a remote model host, not needed to drive: a failed download leaves openpilot working
  # (skipped in CI, or with OPENPILOT_BIG_ONNX=0)
  python3 openpilot/selfdrive/modeld/big_onnx.py fetch || echo "warning: big model onnx download failed, retry with: tools/lfs.sh pull" >&2
  exit 0
fi

exec ./lfs.py "$@"
