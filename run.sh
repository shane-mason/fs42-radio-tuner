#!/usr/bin/env bash
# Activate the virtual env and start the tuner.
set -euo pipefail
cd "$(dirname "$0")"

source env/bin/activate
python analog_radio_tuner.py "$@"
