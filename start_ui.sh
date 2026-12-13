#!/usr/bin/env bash
# Starts the web UI.  Extra args are passed through, e.g.:
#   ./start_ui.sh --host 0.0.0.0 --token mysecret --root ~/Pictures/ImgHarvest
cd "$(dirname "$0")"
[ -f .venv/bin/activate ] && . .venv/bin/activate
exec python -m imgharvest ui "$@"
