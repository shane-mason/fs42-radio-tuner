#!/usr/bin/env bash
# Create the python virtual env in ./env and install dependencies.
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv env
env/bin/pip install --upgrade pip
env/bin/pip install -r requirements.txt

echo "Installed into $(pwd)/env"
