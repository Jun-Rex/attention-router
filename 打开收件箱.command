#!/bin/sh
set -eu
if [ -x "$HOME/.local/bin/attention" ]; then
  exec "$HOME/.local/bin/attention" review
fi
cd "$(dirname "$0")"
exec python3 -B skills/attention-router/scripts/attention.py review
